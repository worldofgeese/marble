#!/usr/bin/env python3
"""Rehearse the factory's next image and ship it (spec: Forgejo issue #27,
"Upgrading the factory"; built in issue #34). The second factory step of the
post-update pass, after factory-build.

1. Rehearses the new image on a copy of the factory's two volumes, in a
   container with no network, so it reaches nothing outside: the supervisor's
   /health, `bd migrate schema` (the bead store's Dolt migration) and a read of
   the store, `gc doctor` with no check failing that doesn't fail in the live
   factory, and an OpenCode TUI that still takes --model, --session and
   --prompt (Gas City's opencode provider passes them). Then the previous image
   starts on the migrated copy, so the rollback is known to work too.
2. Ships it when the rehearsal passes and no other agent claims the files or
   drifted units: pushes the tag bump to main, fast-forwards the live
   checkout without installing it, and starts marble-upgrade@<pass>.service
   on the host. That unit waits for this pass to end, installs the bundle,
   restarts the factory on the new image, and goes back to the previous one
   when the new factory fails its health check (marble/marble-upgrade.py).

A failed pre-publication rehearsal no longer drops the commit or the new image:
transient failures are left for the formula's native retry, and the next pass
handles any residue.
"""
import json
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import FORGEJO_WEB, PASS, PASS_DIR, REPO, done, host  # noqa: E402
import deploy  # noqa: E402
import native_worktree as wt  # noqa: E402

FILES = {"marble/Containerfile", "openclaw.quadlets"}
TUI_FLAGS = ("--model", "--session", "--prompt")

# The rehearsal's time limits (bead home-manager-832c.28). A step attempt has
# 255 s before run-step's MARBLE_STEP_DEADLINE (STEP_TIMEOUT 270 s less its 15 s
# margin), and up to about 12 s of that go before the rehearsal starts.
# Measured 12-09 to 12-12: the volume copy took 144-159 s on a quiet disk and
# 215-248 s under storage contention (pass gcg-202033 timed out all three
# attempts at 250 s); the work after it took 48-66 s. The copy now leaves out
# about half of what it read, so the contended worst case is about 130 s.
# COPY_LIMIT gives it 160 s; the copy, the rest (66 s) and the cleanup fit in
# REHEARSAL_TIMEOUT, and that with the 12 s and the 5 s kill grace fits in 255 s.
REHEARSAL_TIMEOUT = 230
COPY_LIMIT = 160

# Runs on the host. Prints `ok <what>` or `fail <what>` lines; any fail fails the rehearsal.
REHEARSE = r"""
set -u -o pipefail
new=$1 old=$2
c=marble-rehearsal
health='curl -fsS -o /dev/null --max-time 5 --retry 30 --retry-connrefused --retry-delay 3 http://127.0.0.1:8372/health'
copy_limit=__COPY_LIMIT__
cleanup() {
  # -t 0: the scratch containers hold nothing worth a clean stop. After a
  # timeout, timeout(1) kills the script 5 s after its TERM, and pass gcg-202033
  # left marble-rehearsal and both volumes behind: "rm -t 10" outlived those 5 s.
  podman rm -f -t 0 "$c" >/dev/null 2>&1 || :
  podman rm -f -t 0 "$c-copy" >/dev/null 2>&1 || :
  podman volume rm -f "$c-home" "$c-work" >/dev/null 2>&1 || :
}
copy_volumes() {
  # Refuse a copy when tar detects files changing or becoming unreadable.
  # Returns 0 copied, 75 worth a retry, 1 or 78 not (copy_why says which):
  # - a live bead store (a .dolt directory) changed while tar read it: 75, a
  #   later attempt can find it quiet;
  # - any other live file changed or vanished: 78, a path this copy should
  #   exclude, the same on every attempt (pass ma-e5fhd failed all three on git
  #   churn in the gc supervisor's 2 GB pack cache, .gc/cache: start() lays an
  #   overlay over the live cache instead of copying it; a scratch rehearsal then
  #   failed on the orders' state in city/.gc/runtime/packs, which the city
  #   rebuilds; city/.beads/eventsData is the same telemetry as home's;
  #   bead home-manager-832c.11.31);
  # - the copy took over $copy_limit s: 75, a slow disk (pass gcg-202033).
  # - tar failed otherwise: 1; podman could not create the volumes or run the
  #   copy (podman's own 125-127): 75.
  # The copy also leaves out bulk the rehearsal does not test and gc rebuilds or
  # never reads, half of the 13 GB it copied on 12-12 (bead home-manager-832c.28):
  # home's .cache/blot-src (a 5 GB git checkout only blot/build.sh uses), .npm
  # (npm's download cache) and work's passes (the report files of past passes;
  # neither gc, bd nor gc doctor read them). The bead stores, the city and the
  # rigs are still copied whole, so the migration, gc doctor and the rollback
  # still run on the factory's real data.
  # Dolt changes only a store's manifest, journal index and chunk journal
  # (noms/vvvv…); its table files never change. The big copy leaves those three
  # out and a second tar takes them last, in that order, within about a second.
  # The live hq store appends to its journal every few seconds, so four of
  # seven scratch copies saw it change: the journal alone may change while tar
  # reads it. Dolt appends checksummed records into zeroed space at its end, so
  # the copy is the store as a crash would leave it, and the migration, the
  # store read, gc doctor and the rollback below run on exactly that copy.
  # The supervisor's and the city's .gc/events.jsonl are append-only and grow
  # every few seconds, so tar may see either change: the copy is then a prefix
  # of the log. gc reads a log whose last line is torn, but appends its next
  # event to that line (scratch rehearsal, bead home-manager-832c.11.36), so
  # the copy drops any partial last line and keeps whole events only.
  cleanup
  copy_why="podman could not run the copy"
  podman volume create "$c-home" >/dev/null && podman volume create "$c-work" >/dev/null || return 75
  timeout --foreground --kill-after=10 "$copy_limit" \
  podman run --rm --name "$c-copy" --network none --user 0 --entrypoint bash -v openclaw_marble_home:/from/home:ro \
    -v openclaw_marble_work:/from/work:ro -v "$c-home":/to/home -v "$c-work":/to/work "$new" \
    -c 'set -o pipefail; err=$(mktemp) || exit 1;
        # The reading side decides, even when the extracting side then fails too.
        st() {
          cat "$err" >&2
          [ "$1" = 0 ] && [ "$2" = 0 ] && return 0
          [ "$1" = 1 ] || exit 1
          changed=$(grep -vx -e "$tol" "$err" | sed -n "s/^tar: \(.*\): \(file changed as we read it\|File removed before we read it\|File shrank by .*\)$/\1/p")
          if [ -z "$changed" ]; then grep -qx -e "$tol" "$err" && [ "$2" = 0 ] && return 0; exit 1; fi
          printf "%s\n" "$changed" | grep -qv "/\.dolt\(/\|$\)" && exit 78
          exit 75
        };
        tol="tar: \./\(city/\)\?\.gc/events\.jsonl: file changed as we read it";
        tar -C /from/home -cf - --exclude=./.cache/blot-src --exclude=./.npm --exclude=./.beads/eventsData --exclude=./.gc/cache --exclude=./.gc/*.sock --exclude=./.gc/events.jsonl.rotating-* . 2>"$err" | tar -C /to/home -xpf -; st "${PIPESTATUS[@]}";
        tar -C /from/work -cf - --exclude=./passes --exclude=*/.beads/dolt/server.log --exclude=*/.beads/dolt/proxy.log --exclude=./city/.gc/runtime/session-reconciler-trace --exclude=./city/.gc/runtime/core.control-dispatcher-trace.log --exclude=./city/.gc/runtime/packs --exclude=./city/.beads/eventsData --exclude=./city/.gc/*.sock --exclude=./city/.gc/events.jsonl.rotating-* --exclude=*/.dolt-backup --exclude=*/.dolt/noms/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv --exclude=*/.dolt/noms/journal.idx --exclude=*/.dolt/noms/manifest . 2>"$err" | tar -C /to/work -xpf -; st "${PIPESTATUS[@]}";
        for f in /to/home/.gc/events.jsonl /to/work/city/.gc/events.jsonl; do
          if [ -s "$f" ] && [ -n "$(tail -c 1 "$f")" ]; then truncate -s "-$(tail -n 1 "$f" | wc -c)" "$f" || exit 1; fi;
        done;
        hot=$(mktemp) && (cd /from/work && for n in manifest journal.idx vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv; do find . -path "*/.dolt/noms/$n" -print0 || exit 1; done) >"$hot" || exit 1;
        tol="tar: .*/\.dolt/noms/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv: file changed as we read it";
        tar -C /from/work --null --no-recursion -T "$hot" -cf - 2>"$err" | tar -C /to/work -xpf -; st "${PIPESTATUS[@]}"'
  rc=$?
  case $rc in
    0) return 0 ;;
    75) copy_why="the live bead store wrote while tar read it"; return 75 ;;
    78) copy_why="a live file changed while tar read it"; return 78 ;;
    1) copy_why="tar failed"; return 1 ;;
    124) copy_why="the copy took over $copy_limit s"; return 75 ;;
  esac
  return 75
}
start() {
  # opencode.json reads the gateway key file: without it, OpenCode can't start
  # (issue #211; bead home-manager-832c.10.23). --network none: it reaches nothing.
  # The live pack cache as the lower layer of a throwaway overlay (:O): gc
  # doctor fails builtin-pack-imports, expanded-config-load and
  # packv2-import-state without it, and gc takes a lock file in it, so a
  # read-only mount fails too ("opening repo cache lock file: … read-only file
  # system"). The live cache is never written.
  # The image's entrypoint (marble/entrypoint.sh) reads marble_forgejo_token at
  # every start, as the quadlet mounts it, so the rehearsal starts the image the
  # way the factory does (bead home-manager-832c.12.20). Like the quadlet, it
  # mounts Podman secret marble_forgejo_admin_token at that path (ADR-0007,
  # bead home-manager-832c.12.25.1: the older marble_forgejo_token is revoked).
  podman run -d --name $c --network none --init -e OPENCODE_CONFIG=/srv/marble/city/opencode.json \
    --secret factory_omniroute_api_key,uid=1000,gid=1000,mode=0400 \
    --secret marble_forgejo_admin_token,target=marble_forgejo_token,uid=1000,gid=1000,mode=0400 \
    -v $c-home:/home/marble -v $c-work:/srv/marble \
    -v "$home_data/.gc/cache:/home/marble/.gc/cache:O" "$1" >/dev/null && podman exec $c sh -c "$health" 2>/dev/null
}
home_data=$(podman volume inspect --format '{{.Mountpoint}}' openclaw_marble_home)
in_city() { podman exec -w /srv/marble/city $c "$@"; }
doctor() {
  container=$1 target=$2 limit=$3
  payload=$(podman exec -w /srv/marble/city "$container" timeout "$limit" gc doctor --json 2>/dev/null)
  status=$?
  if [ "$status" -gt 1 ] || ! printf '%s\n' "$payload" | jq -e \
      'type == "object" and (.results | type == "array") and (.results | length > 0) and
      all(.results[]; type == "object" and (.name | type == "string") and (.status | type == "string"))' \
      >/dev/null; then
    echo "fail gc doctor could not read $target checks"
    return 1
  fi
  if ! printf '%s\n' "$payload" | jq -r '.results[] | select(.status == "error") | .name' \
      | sort >"$doctor_dir/$target"; then
    echo "fail gc doctor could not process $target checks"
    return 1
  fi
}
doctor_pid=
doctor_dir=$(mktemp -d) || { echo "fail cannot create doctor scratch directory"; exit 1; }
trap 'if [ -n "${doctor_pid:-}" ]; then wait "$doctor_pid" 2>/dev/null || :; fi; cleanup; rm -f -- "$doctor_dir/live" "$doctor_dir/new"; rmdir -- "$doctor_dir"' EXIT
# On the step's timeout, stop the live doctor instead of waiting for it, so the
# cleanup runs inside the 5 s before KILL.
trap 'if [ -n "${doctor_pid:-}" ]; then kill "$doctor_pid" 2>/dev/null || :; fi; exit 143' TERM
# The live factory's gc doctor takes about 100 s when idle and longer while the
# copy reads its volumes: 120 s timed it out in a scratch rehearsal (bead
# home-manager-832c.11.31). 200 s still ends inside REHEARSAL_TIMEOUT.
doctor marble live 200 &
doctor_pid=$!
copy_volumes
case $? in
  0) echo "ok copied the factory's volumes" ;;
  *) echo "fail cannot copy the factory's volumes: $copy_why"; exit 0 ;;
esac
start "$new" && echo "ok /health answers on $new" || { echo "fail /health does not answer on $new"; exit 0; }
in_city timeout 90 bd migrate schema >/dev/null 2>&1 && echo "ok bd migrate schema" || echo "fail bd migrate schema"
in_city timeout 60 bd list --all --limit 1 --json >/dev/null 2>&1 && echo "ok the bead store reads" \
  || echo "fail the bead store does not read after the migration"
help=$(podman exec $c opencode --help 2>&1)
for f in __FLAGS__; do
  printf '%s\n' "$help" | grep -q -e "$f\b" && echo "ok opencode takes $f" || echo "fail opencode's TUI has no $f"
done
doctor "$c" new 120 || exit 0
wait "$doctor_pid" || exit 0
doctor_pid=
# order-firing-current is a live-clock check; an offline (--network none)
# snapshot container ages ~90s during copy_volumes + bd migrate, so short-interval
# orders can cross their staleness window without any regression in the image.
new_errors=$(comm -13 "$doctor_dir/live" "$doctor_dir/new" | awk '$0 != "order-firing-current"' | paste -sd, -) \
  || { echo "fail cannot compare gc doctor results"; exit 0; }
[ -z "$new_errors" ] && echo "ok gc doctor fails no check that passes live" || echo "fail gc doctor: $new_errors"
podman stop -t 120 $c >/dev/null; podman rm $c >/dev/null
start "$old" && in_city timeout 60 bd list --all --limit 1 --json >/dev/null 2>&1 \
  && echo "ok the previous image $old runs on the migrated copy" \
  || echo "fail the previous image $old does not run on the migrated copy: no rollback"
""".replace("__FLAGS__", " ".join(TUI_FLAGS)).replace("__COPY_LIMIT__", str(COPY_LIMIT))


def rehearsal_failures(lines, tag, previous):
    failed = [line[5:] for line in lines if line.startswith("fail ")]
    required = [
        "ok copied the factory's volumes",
        f"ok /health answers on {tag}",
        "ok bd migrate schema",
        "ok the bead store reads",
        *(f"ok opencode takes {flag}" for flag in TUI_FLAGS),
        "ok gc doctor fails no check that passes live",
        f"ok the previous image {previous} runs on the migrated copy",
    ]
    failed.extend(f"missing rehearsal proof: {line}" for line in required if line not in lines)
    return failed


def classify_rehearsal(lines, tag, previous):
    """Choose a stable reason from raw rehearsal lines, not the stripped summary.

    rehearsal_failures() removes `fail ` for the summary and adds missing-proof
    lines; classifying its result would miss every real failure pattern.
    """
    transient = (
        (f"the rehearsal took over {REHEARSAL_TIMEOUT} s", "rehearsal_timeout"),
        (f"fail cannot copy the factory's volumes: the copy took over {COPY_LIMIT} s",
         "rehearsal_timeout"),
        ("fail cannot copy the factory's volumes: podman could not run the copy",
         "volume_copy_unavailable"),
        ("fail cannot copy the factory's volumes: the live bead store wrote while tar read it",
         "volume_copy_store_write"),
        (f"fail /health does not answer on {tag}", "health_not_ready"),
        ("fail gc doctor could not read ", "doctor_read_failed"),
        ("fail gc doctor could not process ", "doctor_process_failed"),
        ("fail cannot compare gc doctor results", "doctor_compare_failed"),
    )
    hard = (
        ("fail gc doctor: ", "doctor_regression"),
        ("fail cannot create doctor scratch directory", "scratch_dir_failed"),
        # A live file tar saw change is a path the copy does not exclude: every
        # retry copies the same live city and fails the same way (pass ma-e5fhd).
        ("fail cannot copy the factory's volumes: a live file changed while tar read it",
         "volume_copy_live_change"),
        ("fail cannot copy the factory's volumes: tar failed", "volume_copy_failed"),
        ("fail bd migrate schema", "schema_migration_failed"),
        ("fail the bead store does not read after the migration", "store_read_failed"),
        ("fail opencode's TUI has no ", "opencode_flag_failed"),
        (f"fail the previous image {previous} does not run on the migrated copy: no rollback",
         "rollback_failed"),
        ("the clone holds other commits", "clone_commit_guard"),
        ("cannot read the live checkout", "claim_check_failed"),
        ("the push failed", "push_failed"),
        ("did not fast-forward", "fast_forward_failed"),
        ("did not start", "upgrade_unit_start_failed"),
    )
    for pattern, reason in hard:
        if any(pattern in line for line in lines):
            return reason, False
    for pattern, reason in transient:
        if any(pattern in line for line in lines):
            return reason, True
    return "rehearsal_failed", False


def factory_meta(state, result):
    return {"marble.result": result, "marble.change": "upgrade", "marble.class": "factory",
            "marble.title": f"factory image {state['tag']}", "marble.image": state["tag"]}


def fail_attempt(state, why, reason, transient=False):
    # The commit and image survive: a retry needs both, and the next pass handles residue.
    done("fail", f"Factory image {state['tag']} ({state['what']}): not shipped: {why}.",
         {**factory_meta(state, "failed"),
          "gc.failure_class": "transient" if transient else "hard",
          "gc.failure_reason": reason})


def main():
    try:
        state = json.loads((PASS_DIR / "factory.json").read_text())
    except (OSError, ValueError):
        done("pass", "No new factory image to rehearse (factory-build built none).",
             {"marble.result": "skipped"})
    tag, previous, commit = state["tag"], state["previous"], state["commit"]
    # Ship only factory-build's own commit: a model session that outlived its
    # pass can commit into the clone too.
    # factory-build records the exact worktree receipt it committed from.
    # Guard that worktree, not the shared clone, so another agent's edit to the
    # shared checkout cannot change which commit ships.
    worktree_bead = state.get("worktree_bead") or f"{PASS}/upgrade"
    try:
        receipt = wt.read_receipt(worktree_bead, pass_dir=PASS_DIR)
        wt.verify_identity(receipt, bead_id=worktree_bead, repo=deploy.CLONE)
        wt.verify(bead_id=worktree_bead, receipt=receipt, repo=deploy.CLONE)
        deploy.WORKTREE = receipt["path"]
    except (wt.ReceiptError, OSError, ValueError, subprocess.SubprocessError) as e:
        fail_attempt(state, f"cannot verify factory-build's worktree receipt: {e}",
                     "clone_commit_guard")
    deploy.git("fetch", "-q", "origin")
    if deploy.git("rev-list", "origin/main..HEAD").split() != [commit]:
        fail_attempt(state, f"the worktree holds other commits than factory-build's {commit[:9]}",
                     "clone_commit_guard")

    script = f"bash -c {shlex.quote(REHEARSE)} rehearse {shlex.quote(tag)} {shlex.quote(previous)}"
    try:
        proc = host(script, timeout=REHEARSAL_TIMEOUT)
    except subprocess.TimeoutExpired:
        fail_attempt(state, f"the rehearsal took over {REHEARSAL_TIMEOUT} s", "rehearsal_timeout",
                     transient=True)
    lines = proc.stdout.decode(errors="replace").splitlines()
    (PASS_DIR / "factory-rehearsal.txt").write_text("\n".join(lines) + "\n" + proc.stderr.decode(errors="replace"))
    failed = rehearsal_failures(lines, tag, previous)
    if proc.returncode != 0 or failed or not lines:
        reason, transient = classify_rehearsal(lines, tag, previous)
        # The rehearsal's own transient failures use `exit 0`. Any other
        # nonzero shell exit is unclassified, except the scratch-dir guard.
        if proc.returncode != 0 and reason != "scratch_dir_failed":
            reason, transient = "rehearsal_failed", False
        fail_attempt(state, "the rehearsal failed: " + ("; ".join(failed) or f"exit {proc.returncode}"),
                     reason, transient)

    try:
        claimed_files, claimed_units = deploy.live_claims()
    except RuntimeError as e:
        fail_attempt(state, str(e), "claim_check_failed")
    hit = sorted(FILES & claimed_files) + sorted(claimed_units)
    if hit:
        done("pass", f"Factory image {state['tag']} ({state['what']}): not shipped: "
             f"another agent's claim on {', '.join(hit)}.", {"marble.result": "skipped"})
    push = subprocess.run(["git", "-C", deploy.WORKTREE, "push", "-q", "origin", "HEAD:main"], capture_output=True,
                          text=True, timeout=120)
    if push.returncode != 0:
        fail_attempt(state, f"the push failed: {push.stderr.strip()[-200:]}", "push_failed")
    try:
        wt.cleanup(worktree_bead, receipt=receipt, repo=deploy.CLONE)
    except Exception:
        pass
    link = f"{FORGEJO_WEB}/{REPO}/commit/{commit}"
    meta = {"marble.result": "queued", "marble.change": "upgrade", "marble.class": "factory",
            "marble.title": f"factory image {tag}", "marble.image": tag, "marble.commit": commit}
    ff = host("cd ~/openclaw-config && git pull -q --ff-only </dev/null && git show HEAD:marble/host-pin.sh | bash -s -- HEAD >/dev/null", timeout=120)
    if ff.returncode != 0:
        deploy.notice("a deploy stopped: the fast-forward failed",
                      f"Pass {PASS} pushed the factory upgrade {link}, but `git pull --ff-only` in "
                      "~/openclaw-config failed, so the factory stays on its image.")
        done("fail", f"factory: image {tag} ({state['what']}): pushed as {link}, but the live checkout did not "
             "fast-forward, so the factory stays on its image.",
             {**meta, "marble.result": "failed", "gc.failure_class": "hard",
              "gc.failure_reason": "fast_forward_failed"})
    unit = f"marble-upgrade@{PASS}.service"
    start = host(f"systemctl --user start --no-block {shlex.quote(unit)}", timeout=60)
    if start.returncode != 0:
        done("fail", f"factory: image {tag}: pushed as {link}, but {unit} did not start: "
             f"{start.stderr.decode(errors='replace').strip()[-200:]}",
             {**meta, "marble.result": "failed", "gc.failure_class": "hard",
              "gc.failure_reason": "upgrade_unit_start_failed"})
    done("pass", f"factory: image {tag} ({state['what']}), rehearsed on a copy of the factory's data. Commit "
         f"{link}. {unit} restarts the factory on it after this pass and goes back to {previous} if its "
         "health check fails.", meta)


if __name__ == "__main__":
    main()
