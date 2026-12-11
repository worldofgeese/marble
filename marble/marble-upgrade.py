#!/usr/bin/env python3
"""Restart the factory on its new image after the pass that built it, and go
back to the previous image when the new one fails its health check (spec:
Forgejo issue #27, "Upgrading the factory"; built in issue #34).

Runs on loving-kypris as marble-upgrade@<pass>.service, which the pass's
factory-upgrade step starts once it has pushed the tag bump (the commit with
`Marble-Change: <pass>/upgrade`) and fast-forwarded ~/openclaw-config. This
script:

1. waits until the pass's root bead is closed, for up to an hour;
2. installs the bundle and restarts marble.service, so the factory runs on
   the tag the bundle now names, unless the drift check shows another unit
   than the factory's changed (another agent's claim);
3. runs the container's health check until it passes, for up to 6 minutes;
4. when it doesn't pass, or the pass never ended, or another agent's claim
   stopped the install: reverts the tag bump as Marble, pushes, installs and
   restarts the factory on the previous image, and checks its health again.

It ends by telling Tao through the factory's mail: silent when the factory is
upgraded or the upgrade was undone, loud when the undo failed. It records
marble.upgrade on the pass (upgraded, undone or undo-failed). The pass's
factory.json names the one commit, tag and previous image this script may
ship; a missing or disagreeing value stops it before install or undo. No
image is deleted from the host.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path.home() / "openclaw-config"
CITY = "/srv/marble/city"
FORGEJO = "https://paphos.hound-celsius.ts.net/kypris/openclaw-config"
PASS_WAIT = 3600
HEALTHY_WITHIN = 360
MARBLE = ["-c", "user.name=Marble", "-c", "user.email=marble@loving-kypris.hound-celsius.ts.net"]


def run(*args, timeout=120, check=True):
    proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {(proc.stdout + proc.stderr).strip()[-300:]}")
    return proc.stdout.strip()


def git(*args):
    return run("git", "-C", str(REPO), *args)


def factory(*args, timeout=60):
    return run("podman", "exec", "-w", CITY, "marble", *args, timeout=timeout)


def factory_state(pass_id):
    """Read the pass's factory.json from the factory; fail closed on any gap."""
    path = f"{Path(CITY).parent}/passes/{pass_id}/factory.json"
    try:
        state = json.loads(factory("cat", path))
    except (RuntimeError, ValueError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"cannot read {path}: {e}") from e
    if not isinstance(state, dict):
        raise RuntimeError(f"{path} is not a JSON object")
    for key in ("tag", "previous", "commit"):
        if not isinstance(state.get(key), str) or not state[key].strip():
            raise RuntimeError(f"{path} has no {key}")
    return state


def log(message):
    print(message, flush=True)


def pass_closed(pass_id):
    try:
        data = json.loads(factory("gc", "bd", "show", pass_id, "--json"))
    except (RuntimeError, ValueError, subprocess.SubprocessError):
        return False  # the factory is restarting or busy: ask again
    return (data[0] if isinstance(data, list) else data).get("status") == "closed"


def running_image():
    return run("podman", "inspect", "marble", "--format", "{{.ImageName}}", check=False)


def bundle_image():
    found = re.findall(r"^Image=(localhost/marble:\S+)$", (REPO / "openclaw.quadlets").read_text(), re.M)
    if len(found) != 1:
        raise RuntimeError(f"openclaw.quadlets names {len(found)} factory images")
    return found[0]


def install():
    """Install the bundle; refuses when a unit other than the factory's drifted."""
    drift = subprocess.run(["./quadlet-drift.py"], cwd=REPO, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=120).stdout
    others = [l.split()[1] for l in drift.splitlines()
              if re.match(r"^(DRIFT|MISSING|EXTRA)\s", l) and not l.split()[1].startswith("marble.")]
    if others:
        return f"the drift check shows units another agent changed: {', '.join(others)}"
    proc = subprocess.run(["podman", "quadlet", "install", "openclaw.quadlets", "--replace"], cwd=REPO,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"podman quadlet install failed: {(proc.stdout + proc.stderr).strip()[-300:]}")
    run(str(REPO / "quadlet-drift.py"), "--prune", timeout=600)  # units the bundle no longer holds (issue #232)
    run("systemctl", "--user", "daemon-reload")
    return None


def restart_healthy(image):
    """Restart the factory and run its health check until it passes on image."""
    run("systemctl", "--user", "restart", "marble.service", timeout=420, check=False)
    deadline = time.monotonic() + HEALTHY_WITHIN
    while time.monotonic() < deadline:
        if running_image() == image and subprocess.run(
                ["podman", "healthcheck", "run", "marble"], stdin=subprocess.DEVNULL, capture_output=True,
                timeout=150).returncode == 0:
            return True
        time.sleep(10)
    return False


def migrate_beads_stores():
    """Reconcile bd schema migrations on the live city and rig stores after a
    factory image upgrade, then verify gc ready can open all stores."""
    script = (
        'set -e; '
        'if [ -d /srv/marble/city/.beads ]; then '
        '  (cd /srv/marble/city && bd migrate schema); '
        'fi; '
        'for dir in /srv/marble/*; do '
        '  if [ "$dir" != "/srv/marble/city" ] && [ -f "$dir/.beads/metadata.json" ]; then '
        '    (cd "$dir" && bd migrate schema --force); '
        '  fi; '
        'done; '
        'cd /srv/marble/city && gc ready --status open --json --limit 1 >/dev/null'
    )
    try:
        factory("sh", "-c", script, timeout=180)
        return None
    except (RuntimeError, subprocess.SubprocessError) as e:
        return f"beads schema migration / gc ready failed: {e}"


def mail(pass_id, subject, body, loud):
    kind = re.sub(r"[^a-z]+", "-", subject.lower())[:40]
    for _ in range(3):  # the factory may still be starting its store
        try:
            factory("gc", "mail", "send", "human", "-s", ("" if loud else "[silent] ") + f"Marble: {subject}",
                    "-m", body, "--dedup", f"marble-upgrade-{pass_id}-{kind}")
            return
        except (RuntimeError, subprocess.SubprocessError) as e:
            log(f"mail failed: {e}")
            time.sleep(30)


def record(pass_id, result):
    try:
        factory("gc", "bd", "update", pass_id, "--set-metadata", f"marble.upgrade={result}")
    except (RuntimeError, subprocess.SubprocessError) as e:
        log(f"cannot record marble.upgrade={result} on {pass_id}: {e}")


def undo(pass_id, commit, new, previous, why, restarted):
    log(f"undoing the upgrade to {new}: {why}")
    try:
        subject = git("log", "-1", "--format=%s", commit)
        git(*MARBLE, "revert", "--no-commit", commit)
        git(*MARBLE, "commit", "-q", "-m", f'Revert "{subject}"', "-m", f"The factory upgrade to {new} is undone: "
            f"{why}.", "-m", f"This reverts commit {commit}.", "-m", f"Marble-Change: {pass_id}/upgrade-undo")
        git("push", "-q", "origin", "HEAD:main")
        revert = git("rev-parse", "HEAD")
        if restarted:
            err = install()
            if err:
                raise RuntimeError(err)
            if not restart_healthy(previous):
                raise RuntimeError(f"the factory is not healthy on {previous} either")
    except (RuntimeError, subprocess.SubprocessError) as e:
        log(f"the undo failed: {e}")
        mail(pass_id, "an undo failed", f"Pass {pass_id}: the factory upgrade to {new} ({FORGEJO}/commit/{commit}) "
             f"failed ({why}), and going back to {previous} failed too: {str(e)[:300]}", loud=True)
        record(pass_id, "undo-failed")
        return 1
    mail(pass_id, f"factory upgrade undone (pass {pass_id})",
         f"Pass {pass_id}: the factory upgrade to {new} ({FORGEJO}/commit/{commit}) is undone: {why}. The factory "
         f"runs on {previous} again. The undo is {FORGEJO}/commit/{revert}.", loud=False)
    record(pass_id, "undone")
    return 0


def main(pass_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", pass_id):
        log(f"unsafe pass id {pass_id!r}")
        return 2
    try:
        state = factory_state(pass_id)
    except RuntimeError as e:
        log(str(e))
        return 1
    deadline = time.monotonic() + PASS_WAIT
    while not pass_closed(pass_id):
        if time.monotonic() > deadline:
            break
        time.sleep(20)
    ended = pass_closed(pass_id)
    # factory-upgrade fast-forwarded the checkout already; this catches up if it moved on.
    try:
        git("pull", "-q", "--ff-only")
    except (RuntimeError, subprocess.SubprocessError) as e:
        log(f"the fast-forward failed: {e}")
        return 1
    line = f"^Marble-Change: {pass_id.replace('.', '[.]')}/upgrade$"
    commit = git("log", "-1", "--format=%H", f"--grep={line}", "HEAD", "--", "openclaw.quadlets")
    if not commit or commit not in git("rev-list", "-n", "20", "HEAD").split():
        log(f"no recent upgrade commit of pass {pass_id}: nothing to do")
        return 1
    if commit != state["commit"]:
        log(f"the upgrade commit {commit[:9]} is not pass {pass_id}'s {state['commit'][:9]}")
        return 1
    new, previous = bundle_image(), running_image()
    if new != state["tag"]:
        log(f"the bundle names {new}, not pass {pass_id}'s {state['tag']}")
        return 1
    if previous != state["previous"]:
        log(f"the factory runs on {previous}, not pass {pass_id}'s {state['previous']}")
        return 1
    log(f"pass {pass_id} {'ended' if ended else 'is still open'}; {previous} -> {new} ({commit[:9]})")
    if new == previous:
        log("the factory already runs on the new image")
        return 0
    if not ended:
        return undo(pass_id, commit, new, previous, f"pass {pass_id} did not end within an hour", False)
    for image in (new, previous):
        if subprocess.run(["podman", "image", "exists", image], stdin=subprocess.DEVNULL).returncode != 0:
            return undo(pass_id, commit, new, previous, f"the image {image} is not on the host", False)
    err = install()
    if err:
        return undo(pass_id, commit, new, previous, err, False)
    if not restart_healthy(new):
        return undo(pass_id, commit, new, previous, f"its health check (`podman healthcheck run marble`) did not "
                    f"pass within {HEALTHY_WITHIN // 60} minutes of the restart", True)
    migrate_err = migrate_beads_stores()
    if migrate_err:
        return undo(pass_id, commit, new, previous, migrate_err, True)
    log(f"the factory runs on {new} and is healthy")
    mail(pass_id, f"factory upgraded (pass {pass_id})",
         f"Pass {pass_id}: the factory runs on {new} ({FORGEJO}/commit/{commit}) and passed its health check. "
         f"{previous} stays on the host for a rollback.", loud=False)
    record(pass_id, "upgraded")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
