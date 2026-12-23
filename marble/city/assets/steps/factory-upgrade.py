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
   when the new factory fails its health check (host/marble-upgrade.py).

Two lanes (ADR-0015 step 5), dormant while Marble's clone is the state clone:
factory-build makes one commit and this step ships it as before. Once Marble's
clone is a repository of its own (step 6), factory-build makes commit A (the
Containerfile, in Marble's lane) and commit B (the tag bump in
openclaw.quadlets, in the state lane); this step pushes A to Marble's main and
checks it is there before B, which names A's image, ships.

A failed pre-publication rehearsal no longer drops the commit or the new image:
transient failures are left for the formula's native retry, and the next pass
handles any residue.
"""
import json
import math
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import FORGEJO_WEB, HOST_KILL_GRACE, PASS, PASS_DIR, REPO, budget, done, host  # noqa: E402
import deploy  # noqa: E402
import native_worktree as wt  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
# The claims that stop the ship: the Containerfile (commit A) and the tag bump
# (commit B). With two clones (ADR-0015 step 6) A is also checked against
# Marble's main.
FILES = {"marble/Containerfile", "openclaw.quadlets"}
TUI_FLAGS = ("--model", "--session", "--prompt")

# The rehearsal's time limits (bead home-manager-832c.28). A step attempt has
# 255 s before run-step's MARBLE_STEP_DEADLINE (STEP_TIMEOUT 270 s less its 15 s
# margin), and up to about 12 s of that go before the rehearsal starts.
# Measured 12-09 to 12-12: the volume copy took 144-159 s on a quiet disk and
# 215-248 s under storage contention (pass gcg-202033 timed out all three
# attempts at 250 s); the work after it took 48-66 s. The copy now leaves out
# about half of what it read, so the contended worst case is about 130 s.
# REHEARSAL_TIMEOUT is the host-side limit of one attempt, launcher included.
# ssh waits HOST_KILL_GRACE + 2 s past it, so the host ends first and its
# output comes back: 12 + 235 + 7 = 254 s of the 255. Inside it the launcher
# keeps LAUNCH_MARGIN s and the rehearsal unit gets the rest as RuntimeMaxSec.
# A passing rehearsal takes at most COPY_LIMIT + COPY_KILL_AFTER (162 s) plus
# the rest (66 s), and the launcher 3 s: 12 + 231 s leaves the ship
# SHIP_RESERVE s (the pull and the host pin took 4 s on 12-09 and 12-11).
# The live gc doctor runs beside the copy and must end AFTER_LIVE_DOCTOR s
# before the unit's limit: the compare, the stop and the rollback come after it.
REHEARSAL_TIMEOUT = 235
COPY_LIMIT = 160
COPY_KILL_AFTER = 2
AFTER_LIVE_DOCTOR = 45
LAUNCH_MARGIN = 3
SHIP_RESERVE = 12
MIN_REHEARSAL = 60  # with less, a rehearsal cannot finish: the work after the copy took 48-66 s
UNIT = "marble-rehearsal.service"

# What systemd runs after the rehearsal unit stops, however it stops: the
# rehearsal ends, RuntimeMaxSec kills it, or the next attempt stops it. A
# killed client cannot skip it (pass gcg-202033 left marble-rehearsal and both
# volumes behind). It stops the live gc doctor in the factory first, the
# rehearsal's load on the factory, then removes the copy and rehearsal
# containers (-t 0: they hold nothing worth a clean stop), the scratch volumes
# and the doctor's scratch directories. systemd expands $, % and \ in
# ExecStopPost and the line sits in single quotes, so it holds none of those or '.
UNIT_CLEANUP = ("exec >/dev/null 2>&1; podman exec marble pkill -f ^marble-rehearsal-doctor; "
                "podman rm -f -t 0 marble-rehearsal; podman rm -f -t 0 marble-rehearsal-copy; "
                "podman volume rm -f marble-rehearsal-home marble-rehearsal-work; "
                "rm -rf ~/.cache/marble-rehearsal-doctor.*")

# Runs on the host and starts the rehearsal as a transient user unit, so the
# cleanup above runs even when ssh, this script or the rehearsal is killed
# (bead home-manager-832c.28). Arguments: the limit in seconds, the new image,
# the previous image, and replace (a pass: stop any earlier rehearsal, which
# runs its cleanup and waits for it, so attempts never overlap) or refuse
# (--rehearse-only: leave a running rehearsal alone). $rehearse and $cleanup
# are set before it. Prints the rehearsal's lines, or one `fail` line of its own.
# Every `fail` line of its own exits 0: verdict() reads a nonzero exit as hard.
# --expand-environment=no: systemd would otherwise expand each ${...} in the
# rehearsal script itself (${PIPESTATUS[@]} became empty, so every copy failed).
LAUNCH = r"""
set -u
limit=$1 new=$2 old=$3 mode=$4
u=__UNIT__
started=$SECONDS
state() { systemctl --user show -p ActiveState --value "$u" 2>/dev/null; }
if [ "$mode" = refuse ]; then
  case $(state) in ''|inactive|failed) ;; *) echo "fail a rehearsal is already running"; exit 0 ;; esac
else
  timeout 100 systemctl --user stop "$u" >/dev/null 2>&1
fi
systemctl --user reset-failed "$u" >/dev/null 2>&1
case $(state) in ''|inactive) ;; *) echo "fail an earlier rehearsal is still stopping"; exit 0 ;; esac
run=$((limit - (SECONDS - started) - __LAUNCH_MARGIN__))
[ "$run" -ge __MIN_REHEARSAL__ ] || { echo "fail no time left to rehearse"; exit 0; }
# systemd-run's output goes to files first, so a unit that never started (it
# printed nothing) can be told apart from one that was stopped.
mkdir -p "$HOME/.cache"
find "$HOME/.cache" -maxdepth 1 -name 'marble-rehearsal-launch.*' -mmin +60 -exec rm -rf {} + 2>/dev/null
d=$(mktemp -d "$HOME/.cache/marble-rehearsal-launch.XXXXXX" 2>&1) ||
  { echo "fail the rehearsal unit did not start: cannot create a scratch directory: $d"; exit 0; }
trap 'rm -rf "$d"' EXIT
show() { cat "$d/out" 2>/dev/null; cat "$d/err" >&2 2>/dev/null; }
# Killed from outside (host(1)'s timeout): the unit stops and cleans up on its own.
trap 'systemctl --user stop --no-block "$u" >/dev/null 2>&1; show; echo "fail the rehearsal took over $run s"; exit 0' TERM
t0=$SECONDS
systemd-run --user --wait --pipe --collect --quiet --expand-environment=no --unit="$u" --setenv=PATH --setenv=HOME \
  -p RuntimeMaxSec="$run" -p KillSignal=SIGKILL -p TimeoutStopSec=90 \
  -p "ExecStopPost=-/bin/bash -c '$cleanup'" \
  /bin/bash -c "$rehearse" rehearse "$new" "$old" "$run" >"$d/out" 2>"$d/err" &
wait $!
rc=$?
show
# systemd-run exits 1 both for a rehearsal that exits 1 and for one RuntimeMaxSec killed.
if [ "$rc" -ne 0 ] && [ $((SECONDS - t0)) -ge "$run" ]; then
  echo "fail the rehearsal took over $run s"
  exit 0
fi
# A unit that never started: systemd-run failed at once and printed nothing
# (a D-Bus or user-manager error, or the unit name still taken).
if [ "$rc" -ne 0 ] && [ $((SECONDS - t0)) -le 2 ] && [ ! -s "$d/out" ]; then
  why=$(head -n 1 "$d/err")
  echo "fail the rehearsal unit did not start: ${why:-exit $rc}"
  exit 0
fi
# The rehearsal itself exits 0 on a failed check, so this is a unit stopped
# from outside: a later attempt stopped it, as it stops any earlier one.
[ "$rc" -ne 0 ] && { echo "fail the rehearsal was stopped before it finished"; exit 0; }
exit 0
""".replace("__UNIT__", UNIT).replace("__LAUNCH_MARGIN__", str(LAUNCH_MARGIN)) \
    .replace("__MIN_REHEARSAL__", str(MIN_REHEARSAL))

# Runs on the host, in the unit LAUNCH starts. Arguments: the new image, the
# previous image and the unit's limit. Prints `ok <what>` or `fail <what>`
# lines; any fail fails the rehearsal. Prints `time <phase> <n> s` to stderr.
REHEARSE = r"""
set -u -o pipefail
new=$1 old=$2 limit=${3:-__REHEARSAL_TIMEOUT__}
started=$SECONDS phase_start=$SECONDS
phase() { echo "time $1 $((SECONDS - phase_start)) s" >&2; phase_start=$SECONDS; }
c=marble-rehearsal
health='curl -fsS -o /dev/null --max-time 5 --retry 30 --retry-connrefused --retry-delay 3 http://127.0.0.1:8372/health'
copy_limit=__COPY_LIMIT__
# The live doctor ends __AFTER_LIVE_DOCTOR__ s before the unit's limit, or the rehearsal
# could not finish after waiting for it.
live_limit=$((limit - __AFTER_LIVE_DOCTOR__))
[ "$live_limit" -ge 1 ] || live_limit=1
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
  #   timeout(1) TERMs the podman client, which ignores TERM, and kills it
  #   __COPY_KILL_AFTER__ s later (137); --init lets the container's tar take the TERM.
  #   The copy's time counts too, whatever its exit status.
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
  # work's state/ holds the controllers' small state files (stall-watch,
  # shepherd, tdarr-*), each replaced whole by a rename every few minutes. tar
  # sees the folder change, or a temporary vanish, on about half the copies
  # (pass gcg-592897 failed hard on "tar: ./state: file changed as we read
  # it"). A renamed file is read whole, old or new, and the rehearsal reads
  # none of them, so a change under state/ is tolerated.
  # The supervisor's and the city's .gc/events.jsonl are append-only and grow
  # every few seconds, so tar may see either change: the copy is then a prefix
  # of the log. gc reads a log whose last line is torn, but appends its next
  # event to that line (scratch rehearsal, bead home-manager-832c.11.36), so
  # the copy drops any partial last line and keeps whole events only.
  cleanup
  copy_why="podman could not run the copy"
  podman volume create "$c-home" >/dev/null && podman volume create "$c-work" >/dev/null || return 75
  t0=$SECONDS
  timeout --foreground --kill-after=__COPY_KILL_AFTER__ "$copy_limit" \
  podman run --rm --init --name "$c-copy" --network none --user 0 --entrypoint bash -v openclaw_marble_home:/from/home:ro \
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
        tol="tar: \./\(\(city/\)\?\.gc/events\.jsonl: file changed as we read it\|state\(/[^:]*\)\?: \(file changed as we read it\|File removed before we read it\)\)";
        tar -C /from/home -cf - --exclude=./.cache/blot-src --exclude=./.npm/* --exclude=./.beads/eventsData --exclude=./.gc/cache --exclude=./.gc/*.sock --exclude=./.gc/events.jsonl.rotating-* . 2>"$err" | tar -C /to/home -xpf -; st "${PIPESTATUS[@]}";
        tar -C /from/work -cf - --exclude=./passes/* --exclude=*/.beads/dolt/server.log --exclude=*/.beads/dolt/proxy.log --exclude=*/.beads/dolt/server.log.* --exclude=*/.beads/dolt/proxy.log.* --exclude=./city/.gc/runtime/session-reconciler-trace --exclude=./city/.gc/runtime/core.control-dispatcher-trace.log --exclude=./city/.gc/runtime/packs --exclude=./city/.beads/eventsData --exclude=./city/.gc/*.sock --exclude=./city/.gc/events.jsonl.rotating-* --exclude=*/.dolt-backup --exclude=*/.dolt/noms/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv --exclude=*/.dolt/noms/journal.idx --exclude=*/.dolt/noms/manifest . 2>"$err" | tar -C /to/work -xpf -; st "${PIPESTATUS[@]}";
        for f in /to/home/.gc/events.jsonl /to/work/city/.gc/events.jsonl; do
          if [ -s "$f" ] && [ -n "$(tail -c 1 "$f")" ]; then truncate -s "-$(tail -n 1 "$f" | wc -c)" "$f" || exit 1; fi;
        done;
        hot=$(mktemp) && (cd /from/work && for n in manifest journal.idx vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv; do find . -path "*/.dolt/noms/$n" -print0 || exit 1; done) >"$hot" || exit 1;
        tol="tar: .*/\.dolt/noms/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv: file changed as we read it";
        tar -C /from/work --null --no-recursion -T "$hot" -cf - 2>"$err" | tar -C /to/work -xpf -; st "${PIPESTATUS[@]}"' &
  # In the background, so a TERM to this script runs its trap at once.
  copy_pid=$!
  wait "$copy_pid"
  rc=$?
  copy_pid=
  phase copy
  if [ "$rc" -ne 0 ] && [ $((SECONDS - t0)) -ge "$copy_limit" ]; then rc=124; fi
  case $rc in
    0) return 0 ;;
    75) copy_why="the live bead store wrote while tar read it"; return 75 ;;
    78) copy_why="a live file changed while tar read it"; return 78 ;;
    1) copy_why="tar failed"; return 1 ;;
    124|137) copy_why="the copy took over $copy_limit s"; return 75 ;;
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
  # Tagged, so the cleanup can find the live one in the factory and stop it.
  payload=$(podman exec -w /srv/marble/city "$container" \
    bash -c 'exec -a marble-rehearsal-doctor timeout "$0" gc doctor --json' "$limit" 2>/dev/null)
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
stop_doctor() {
  # Killing the subshell leaves gc doctor running in the factory: stop it there.
  [ -n "${doctor_pid:-}" ] || return 0
  kill "$doctor_pid" 2>/dev/null || :
  podman exec marble pkill -f '^marble-rehearsal-doctor' >/dev/null 2>&1 || :
  doctor_pid=
}
finish() {
  # A failed rehearsal stops the live doctor instead of waiting for it.
  stop_doctor
  if [ -n "${copy_pid:-}" ]; then kill "$copy_pid" 2>/dev/null || :; fi
  cleanup
  rm -f -- "$doctor_dir/live" "$doctor_dir/new"; rmdir -- "$doctor_dir"
}
doctor_pid= copy_pid=
# Under ~/.cache, which the unit's cleanup empties: never /tmp.
doctor_dir=$(mkdir -p ~/.cache && mktemp -d -p ~/.cache marble-rehearsal-doctor.XXXXXX) \
  || { echo "fail cannot create doctor scratch directory"; exit 1; }
trap finish EXIT
# A TERM, even one that comes while the EXIT trap runs, finishes the cleanup.
trap 'trap "" TERM; finish; exit 143' TERM
# The live factory's gc doctor takes about 100 s when idle and longer while the
# copy reads its volumes: 120 s timed it out in a scratch rehearsal (bead
# home-manager-832c.11.31). live_limit keeps it inside the unit's limit.
doctor marble live "$live_limit" &
doctor_pid=$!
copy_volumes
case $? in
  0) echo "ok copied the factory's volumes" ;;
  *) echo "fail cannot copy the factory's volumes: $copy_why"; exit 0 ;;
esac
start "$new" && echo "ok /health answers on $new" || { echo "fail /health does not answer on $new"; exit 0; }
phase start
in_city timeout 90 bd migrate schema >/dev/null 2>&1 && echo "ok bd migrate schema" || echo "fail bd migrate schema"
in_city timeout 60 bd list --all --limit 1 --json >/dev/null 2>&1 && echo "ok the bead store reads" \
  || echo "fail the bead store does not read after the migration"
phase migrate
help=$(podman exec $c opencode --help 2>&1)
for f in __FLAGS__; do
  printf '%s\n' "$help" | grep -q -e "$f\b" && echo "ok opencode takes $f" || echo "fail opencode's TUI has no $f"
done
doctor "$c" new 120 || exit 0
phase doctor
wait "$doctor_pid" || { doctor_pid=; exit 0; }
doctor_pid=
phase live-doctor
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
phase rollback
echo "time total $((SECONDS - started)) s" >&2
"""
for _name, _value in (("__FLAGS__", " ".join(TUI_FLAGS)), ("__COPY_LIMIT__", COPY_LIMIT),
                      ("__COPY_KILL_AFTER__", COPY_KILL_AFTER), ("__AFTER_LIVE_DOCTOR__", AFTER_LIVE_DOCTOR),
                      ("__REHEARSAL_TIMEOUT__", REHEARSAL_TIMEOUT - LAUNCH_MARGIN)):
    REHEARSE = REHEARSE.replace(_name, str(_value))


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
        ("the rehearsal took over ", "rehearsal_timeout"),
        ("fail an earlier rehearsal is still stopping", "rehearsal_busy"),
        ("fail no time left to rehearse", "rehearsal_busy"),
        ("fail a rehearsal is already running", "rehearsal_busy"),
        ("fail the rehearsal was stopped before it finished", "rehearsal_busy"),
        ("fail the rehearsal unit did not start", "rehearsal_unit_start_failed"),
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
        (".service did not start", "upgrade_unit_start_failed"),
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


def rehearsal_limit():
    """The host-side limit of this attempt's rehearsal: REHEARSAL_TIMEOUT, or
    less when less is left before the step's deadline."""
    slack = HOST_KILL_GRACE + 2
    return max(1, min(REHEARSAL_TIMEOUT, math.floor(budget(REHEARSAL_TIMEOUT + slack)) - slack))


def _text(output):
    return output.decode(errors="replace") if isinstance(output, bytes) else (output or "")


def launch_script():
    """LAUNCH with $rehearse and $cleanup set."""
    return f"rehearse={shlex.quote(REHEARSE)}\ncleanup={shlex.quote(UNIT_CLEANUP)}\n{LAUNCH}"


def rehearse(tag, previous, mode="replace"):
    """Rehearse tag on the host through LAUNCH. Returns (stdout lines, stderr,
    exit status or None when ssh outran its wait, the limit used). ssh waits
    HOST_KILL_GRACE + 2 s past the host's limit, so the host ends first and
    its output comes back."""
    limit = rehearsal_limit()
    script = launch_script()
    args = " ".join(shlex.quote(str(a)) for a in (limit, tag, previous, mode))
    try:
        proc = host(f"bash -c {shlex.quote(script)} launch {args}", timeout=limit, slack=HOST_KILL_GRACE + 2)
    except subprocess.TimeoutExpired as e:
        return _text(e.stdout).splitlines(), _text(e.stderr), None, limit
    return _text(proc.stdout).splitlines(), _text(proc.stderr), proc.returncode, limit


def verdict(lines, rc, limit, tag, previous):
    """None when the rehearsal passed, else (why, reason, transient)."""
    if rc in (None, 124, 137):
        reason, transient = classify_rehearsal(lines, tag, previous)
        if transient or reason == "rehearsal_failed":
            return f"the rehearsal took over {limit} s", "rehearsal_timeout", True
        failed = rehearsal_failures(lines, tag, previous)
        return f"the rehearsal took over {limit} s after it failed: " + "; ".join(failed), reason, False
    failed = rehearsal_failures(lines, tag, previous)
    if rc != 0 or failed or not lines:
        reason, transient = classify_rehearsal(lines, tag, previous)
        # The rehearsal's own transient failures use `exit 0`. Any other
        # nonzero shell exit is unclassified, except the scratch-dir guard.
        if rc != 0 and reason != "scratch_dir_failed":
            reason, transient = "rehearsal_failed", False
        return "the rehearsal failed: " + ("; ".join(failed) or f"exit {rc}"), reason, transient
    return None


def rehearse_only(argv):
    """--rehearse-only <image> [<previous image>]: rehearse and print the
    verdict, never ship. The previous image defaults to the live factory's.
    Refuses while another rehearsal runs. Exit 0 passed, 1 failed, 2 usage."""
    if not 1 <= len(argv) <= 2 or argv[0].startswith("-"):
        print("usage: factory-upgrade.py --rehearse-only <image> [<previous image>]", file=sys.stderr)
        return 2
    tag = argv[0]
    if len(argv) == 2:
        previous = argv[1]
    else:
        live = host("podman container inspect marble --format '{{.ImageName}}'", timeout=30)
        previous = _text(live.stdout).strip()
        if live.returncode != 0 or not previous:
            print(f"cannot read the live factory's image: {_text(live.stderr).strip()}", file=sys.stderr)
            return 1
    lines, err, rc, limit = rehearse(tag, previous, mode="refuse")
    print("\n".join(lines))
    if err:
        print(err, end="" if err.endswith("\n") else "\n", file=sys.stderr)
    result = verdict(lines, rc, limit, tag, previous)
    if result:
        why, reason, transient = result
        print(f"rehearsal failed ({reason}, {'transient' if transient else 'hard'}): {why}. Nothing shipped.")
        return 1
    print(f"rehearsal passed: {tag} would ship over {previous}. Nothing shipped.")
    return 0


def own_commits(git_fn, sha, other=""):
    """The commits a worktree must hold over origin/main: sha, and other when
    it is not already on main (commit A under commit B in one worktree)."""
    own = [sha]
    if other and other != sha and not on_main(git_fn, other):
        own.append(other)
    return own


def on_main(git_fn, sha):
    """True when sha is on origin/main in git_fn's repository."""
    try:
        git_fn("merge-base", "--is-ancestor", sha, "origin/main")
    except RuntimeError:
        return False
    return True


def marble_side(state):
    """Verify commit A's own worktree, when factory-build made one (Marble's
    clone a repository of its own): its receipt, or None in one repository."""
    bead = state.get("marble_worktree_bead") or ""
    if not bead:
        return None
    receipt = wt.read_receipt(bead, pass_dir=PASS_DIR)
    wt.verify_identity(receipt, bead_id=bead, repo=deploy.MARBLE_CLONE)
    wt.verify(bead_id=bead, receipt=receipt, repo=deploy.MARBLE_CLONE)
    deploy.MARBLE_WORKTREE = receipt["path"]
    return receipt


def push_main(state, git_fn, worktree, sha, what):
    """Push worktree's HEAD (sha) to origin's main. A push that times out may
    still have landed: fetch and look before calling it failed, so a retry
    never has to ask a person whether main moved."""
    try:
        push = subprocess.run(["git", "-C", worktree, "push", "-q", "origin", "HEAD:main"],
                              capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        try:
            git_fn("fetch", "-q", "origin")
            landed = on_main(git_fn, sha)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            landed = False
        if landed:
            return
        fail_attempt(state, f"{what} did not finish in time, and {sha[:9]} is not on origin's main",
                     "push_timeout", transient=True)
    if push.returncode != 0:
        fail_attempt(state, f"{what} failed: {push.stderr.strip()[-200:]}", "push_failed")


def push_marble_side(state, marble_commit):
    """Push commit A to Marble's main from its own worktree, unless it is
    there already, then check that it is."""
    if not on_main(deploy.marble_git, marble_commit):
        push_main(state, deploy.marble_git, deploy.MARBLE_WORKTREE, marble_commit,
                  "the push of the Containerfile commit to Marble's main")
        deploy.marble_git("fetch", "-q", "origin")
    if not on_main(deploy.marble_git, marble_commit):
        fail_attempt(state, f"the Containerfile commit {marble_commit[:9]} is not on Marble's main",
                     "marble_commit_not_on_main")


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
    # Commit A: in its own worktree once Marble's clone is its own repository,
    # else under commit B in this one. An older factory.json has no A.
    marble_commit = state.get("marble_commit") or ""
    try:
        marble_receipt = marble_side(state) if marble_commit else None
    except (wt.ReceiptError, OSError, ValueError, subprocess.SubprocessError) as e:
        fail_attempt(state, f"cannot verify factory-build's Marble worktree receipt: {e}",
                     "clone_commit_guard")
    # A fetch or rev-list that fails is Forgejo or git not answering: a
    # transient fail the next pass retries, not a run-step crash.
    try:
        deploy.git("fetch", "-q", "origin")
        under = marble_commit if marble_receipt is None else ""
        other = deploy.git("rev-list", "origin/main..HEAD").split() != own_commits(deploy.git, commit, under)
        marble_other = False
        if marble_receipt is not None:
            deploy.marble_git("fetch", "-q", "origin")
            ahead = deploy.marble_git("rev-list", "origin/main..HEAD").split()
            marble_other = (ahead not in ([marble_commit], [])
                            or (not ahead and not on_main(deploy.marble_git, marble_commit)))
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        fail_attempt(state, f"cannot read the worktree's commits against origin: {str(e)[:200]}",
                     "git_unreachable", transient=True)
    if other:
        fail_attempt(state, f"the worktree holds other commits than factory-build's {commit[:9]}",
                     "clone_commit_guard")
    if marble_other:
        fail_attempt(state, f"Marble's worktree holds other commits than factory-build's "
                     f"{marble_commit[:9]}", "clone_commit_guard")

    lines, err, rc, limit = rehearse(tag, previous)
    # Written on a timeout too: the partial output shows where it stopped.
    (PASS_DIR / "factory-rehearsal.txt").write_text("\n".join(lines) + "\n" + err)
    result = verdict(lines, rc, limit, tag, previous)
    if result:
        fail_attempt(state, *result)

    # The rest needs about 10 s; started with less, a timeout would stop it
    # between the push and the fast-forward.
    left = budget()
    if left is not None and left < SHIP_RESERVE:
        fail_attempt(state, f"the rehearsal passed, but it left {left:.0f} s and the ship needs "
                     f"{SHIP_RESERVE} s", "ship_no_time", transient=True)
    try:
        claimed_files, claimed_units = deploy.live_claims()
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        fail_attempt(state, str(e), "claim_check_failed")
    hit = sorted(FILES & claimed_files) + sorted(claimed_units)
    if hit:
        done("pass", f"Factory image {state['tag']} ({state['what']}): not shipped: "
             f"another agent's claim on {', '.join(hit)}.", {"marble.result": "skipped"})
    if marble_receipt is not None:
        push_marble_side(state, marble_commit)
    elif marble_commit and not on_main(deploy.git, marble_commit):
        # One repository: A goes to main in the same push as B, under it.
        try:
            deploy.git("merge-base", "--is-ancestor", marble_commit, "HEAD")
        except RuntimeError:
            fail_attempt(state, f"the Containerfile commit {marble_commit[:9]} is not under the tag bump",
                         "marble_commit_not_on_main")
    push_main(state, deploy.git, deploy.WORKTREE, deploy.git("rev-parse", "HEAD"), "the push")
    try:
        wt.cleanup(worktree_bead, receipt=receipt, repo=deploy.CLONE)
        if marble_receipt is not None:
            wt.cleanup(state["marble_worktree_bead"], receipt=marble_receipt, repo=deploy.MARBLE_CLONE)
    except Exception as e:  # the push landed; reclaim_worktrees sweeps what is left
        print(f"factory-upgrade: worktree cleanup failed: {e}", file=sys.stderr)
    link = f"{FORGEJO_WEB}/{REPO}/commit/{commit}"
    meta = {"marble.result": "queued", "marble.change": "upgrade", "marble.class": "factory",
            "marble.title": f"factory image {tag}", "marble.image": tag, "marble.commit": commit}
    try:
        ff = host(f"cd {STATE_REPO.host_checkout} && git pull -q --ff-only </dev/null && git show HEAD:host/host-pin.sh | bash -s -- HEAD >/dev/null", timeout=120)
        ff_failed = ff.returncode != 0
    except subprocess.TimeoutExpired:
        ff_failed = True
    if ff_failed:
        deploy.notice("a deploy stopped: the fast-forward failed",
                      f"Pass {PASS} pushed the factory upgrade {link}, but `git pull --ff-only` in "
                      f"{STATE_REPO.host_checkout} failed, so the factory stays on its image.")
        done("fail", f"factory: image {tag} ({state['what']}): pushed as {link}, but the live checkout did not "
             "fast-forward, so the factory stays on its image.",
             {**meta, "marble.result": "failed", "gc.failure_class": "hard",
              "gc.failure_reason": "fast_forward_failed"})
    unit = f"marble-upgrade@{PASS}.service"
    try:
        start = host(f"systemctl --user start --no-block {shlex.quote(unit)}", timeout=60)
        why = None if start.returncode == 0 else _text(start.stderr).strip()[-200:]
        what = f"{unit} did not start: {why}"
    except subprocess.TimeoutExpired:
        # ssh is killed first: the host may still have started the unit.
        why = "the step ran out of time"
        what = f"{unit} may have started; check `systemctl --user status {unit}`: {why}"
    if why is not None:
        done("fail", f"factory: image {tag}: pushed as {link}, but {what}",
             {**meta, "marble.result": "failed", "gc.failure_class": "hard",
              "gc.failure_reason": "upgrade_unit_start_failed"})
    done("pass", f"factory: image {tag} ({state['what']}), rehearsed on a copy of the factory's data. Commit "
         f"{link}. {unit} restarts the factory on it after this pass and goes back to {previous} if its "
         "health check fails.", meta)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--rehearse-only"]:
        sys.exit(rehearse_only(sys.argv[2:]))
    main()
