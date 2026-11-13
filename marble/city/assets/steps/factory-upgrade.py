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

A failed rehearsal drops the commit and the new image and fails the step.
"""
import json
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import FORGEJO_WEB, PASS, PASS_DIR, REPO, done, host  # noqa: E402
import deploy  # noqa: E402

FILES = {"marble/Containerfile", "openclaw.quadlets"}
TUI_FLAGS = ("--model", "--session", "--prompt")

# Runs on the host. Prints `ok <what>` or `fail <what>` lines; any fail fails the rehearsal.
REHEARSE = r"""
set -u
new=$1 old=$2
c=marble-rehearsal
health='curl -fsS -o /dev/null --max-time 5 --retry 30 --retry-connrefused --retry-delay 3 http://127.0.0.1:8372/health'
cleanup() { podman rm -f -t 10 $c >/dev/null 2>&1; podman volume rm -f $c-home $c-work >/dev/null 2>&1; }
start() {
  # opencode.json reads the NVIDIA key file: without it, OpenCode can't start (issue #211).
  podman run -d --name $c --network none --init -e OPENCODE_CONFIG=/srv/marble/city/opencode.json \
    --secret nvidia_api_key,uid=1000,gid=1000,mode=0400 \
    -v $c-home:/home/marble -v $c-work:/srv/marble "$1" >/dev/null && podman exec $c sh -c "$health" 2>/dev/null
}
in_city() { podman exec -w /srv/marble/city $c "$@"; }
errors() { jq -r '.results[] | select(.status == "error") | .name' 2>/dev/null | sort; }
cleanup; trap cleanup EXIT
podman exec -w /srv/marble/city marble timeout 120 gc doctor --json 2>/dev/null | errors >/tmp/$c.live &
# A live store: files can go while tar reads them, which only warns.
podman volume create $c-home >/dev/null && podman volume create $c-work >/dev/null &&
podman run --rm --network none --user 0 --entrypoint sh -v openclaw_marble_home:/from/home:ro \
  -v openclaw_marble_work:/from/work:ro -v $c-home:/to/home -v $c-work:/to/work "$new" \
  -c 'for v in home work; do tar -C /from/$v --ignore-failed-read -cf - . 2>/dev/null | tar -C /to/$v -xpf - || exit 1; done' \
  && echo "ok copied the factory's volumes" || { echo "fail cannot copy the factory's volumes"; exit 0; }
start "$new" && echo "ok /health answers on $new" || { echo "fail /health does not answer on $new"; exit 0; }
in_city timeout 90 bd migrate schema >/dev/null 2>&1 && echo "ok bd migrate schema" || echo "fail bd migrate schema"
in_city timeout 60 bd list --all --limit 1 --json >/dev/null 2>&1 && echo "ok the bead store reads" \
  || echo "fail the bead store does not read after the migration"
help=$(podman exec $c opencode --help 2>&1)
for f in __FLAGS__; do
  printf '%s\n' "$help" | grep -q -e "$f\b" && echo "ok opencode takes $f" || echo "fail opencode's TUI has no $f"
done
in_city timeout 120 gc doctor --json 2>/dev/null | errors >/tmp/$c.new
wait
new_errors=$(comm -13 /tmp/$c.live /tmp/$c.new | paste -sd, -)
[ -z "$new_errors" ] && echo "ok gc doctor fails no check that passes live" || echo "fail gc doctor: $new_errors"
rm -f /tmp/$c.live /tmp/$c.new
podman stop -t 120 $c >/dev/null; podman rm $c >/dev/null
start "$old" && in_city timeout 60 bd list --all --limit 1 --json >/dev/null 2>&1 \
  && echo "ok the previous image $old runs on the migrated copy" \
  || echo "fail the previous image $old does not run on the migrated copy: no rollback"
""".replace("__FLAGS__", " ".join(TUI_FLAGS))


def drop(state, why, outcome="fail", result="failed"):
    deploy.git("reset", "-q", "--hard", "origin/main", check=False)
    host(f"podman rmi {shlex.quote(state['tag'])} </dev/null", timeout=60)
    done(outcome, f"Factory image {state['tag']} ({state['what']}): not shipped: {why}.",
         {"marble.result": result, "marble.change": "upgrade", "marble.class": "factory",
          "marble.title": f"factory image {state['tag']}", "marble.image": state["tag"]})


def main():
    try:
        state = json.loads((PASS_DIR / "factory.json").read_text())
    except (OSError, ValueError):
        done("skipped", "No new factory image to rehearse (factory-build built none).")
    tag, previous, commit = state["tag"], state["previous"], state["commit"]
    # Ship only factory-build's own commit: a model session that outlived its
    # pass can commit into the clone too.
    deploy.git("fetch", "-q", "origin")
    if deploy.git("rev-list", "origin/main..HEAD").split() != [commit]:
        drop(state, f"the clone holds other commits than factory-build's {commit[:9]}")

    script = f"bash -c {shlex.quote(REHEARSE)} rehearse {shlex.quote(tag)} {shlex.quote(previous)}"
    try:
        proc = host(script, timeout=250)
    except subprocess.TimeoutExpired:
        drop(state, "the rehearsal took over 250 s")
    lines = proc.stdout.decode(errors="replace").splitlines()
    (PASS_DIR / "factory-rehearsal.txt").write_text("\n".join(lines) + "\n" + proc.stderr.decode(errors="replace"))
    failed = [l[5:] for l in lines if l.startswith("fail ")]
    if proc.returncode != 0 or failed or not lines:
        drop(state, "the rehearsal failed: " + ("; ".join(failed) or f"exit {proc.returncode}"))

    try:
        claimed_files, claimed_units = deploy.live_claims()
    except RuntimeError as e:
        drop(state, str(e))
    hit = sorted(FILES & claimed_files) + sorted(claimed_units)
    if hit:
        drop(state, f"another agent's claim on {', '.join(hit)}", "skipped", "skipped")
    push = subprocess.run(["git", "-C", deploy.CLONE, "push", "-q", "origin", "HEAD:main"], capture_output=True,
                          text=True, timeout=120)
    if push.returncode != 0:
        drop(state, f"the push failed: {push.stderr.strip()[-200:]}")
    link = f"{FORGEJO_WEB}/{REPO}/commit/{commit}"
    meta = {"marble.result": "applied", "marble.change": "upgrade", "marble.class": "factory",
            "marble.title": f"factory image {tag}", "marble.image": tag, "marble.commit": commit}
    ff = host("cd ~/openclaw-config && git pull -q --ff-only </dev/null", timeout=120)
    if ff.returncode != 0:
        deploy.notice("a deploy stopped: the fast-forward failed",
                      f"Pass {PASS} pushed the factory upgrade {link}, but `git pull --ff-only` in "
                      "~/openclaw-config failed, so the factory stays on its image.")
        done("fail", f"factory: image {tag} ({state['what']}): pushed as {link}, but the live checkout did not "
             "fast-forward, so the factory stays on its image.", {**meta, "marble.result": "failed"})
    unit = f"marble-upgrade@{PASS}.service"
    start = host(f"systemctl --user start --no-block {shlex.quote(unit)}", timeout=60)
    if start.returncode != 0:
        done("fail", f"factory: image {tag}: pushed as {link}, but {unit} did not start: "
             f"{start.stderr.decode(errors='replace').strip()[-200:]}", {**meta, "marble.result": "failed"})
    done("pass", f"factory: image {tag} ({state['what']}), rehearsed on a copy of the factory's data. Commit "
         f"{link}. {unit} restarts the factory on it after this pass and goes back to {previous} if its "
         "health check fails.", meta)


if __name__ == "__main__":
    main()
