#!/usr/bin/env python3
"""Nudge or end a model step whose model stopped answering (spec: Forgejo
issue #27, "Models"; built in issue #228).

The stall-watch order runs this every 2 minutes. A model step (classify, or
a change's apply) is quiet when the maintainer has written no part of an
assistant message to OpenCode's database for QUIET, counted from the step's
start (or, for a ready step that no session claimed, from the watch's first
look at it), from the model's last write or from the last nudge. This is what a
model call with no answer looks like: OpenCode shows "Thinking" and never
times out, and a quota error makes it retry for ever.

A quiet step gets a nudge: `gc session submit --intent interrupt_now` stops
the model call and asks the model to go on. When the model writes again, the
count of nudges starts again. After NUDGES nudges and one more QUIET, the
watch ends the pass's model work with nothing changed:

1. It closes the maintainer's sessions, so the model writes nothing more.
2. For classify, it moves classify.json to classify.stalled.json and writes
   {"changes": []}, so the plan step hands on no change. For apply, it verifies
   the change's native worktree receipt from the prepare pass and leaves any
   partial work there for inspection: deploy finds no commit when the model
   made none, and no commit ships unless it carries this pass's Marble-Change
   guard. A receipt that fails verification is reported as a handoff problem;
   the worktree is never deleted or called a generic model failure.
3. It marks the root marble.stalled=<step> and closes the pass's open model
   steps as skipped.

The other steps of the pass then run as usual (verify, report, count). The
report leaves a request open, so that it runs again, and the watchdog doesn't
count the pass as one that worked. The next pass picks its model again.
"""
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import CITY, run, skip_model_steps  # noqa: E402

MINUTES = 6  # the longest quiet time of a working model step was about 4 minutes
QUIET = timedelta(minutes=MINUTES)
NUDGES = 2
OPENCODE_DB = Path.home() / ".local/share/opencode/opencode.db"
PASSES = Path("/srv/marble/passes")


def receipt_repo(pass_dir):
    """Clone identity recorded by the prepare pass, or the default clone."""
    identity = Path(pass_dir) / "worktrees" / "receipt-repo"
    return identity.read_text().strip() if identity.exists() else "/srv/marble/openclaw-config"


CLONE = Path("/srv/marble/openclaw-config")
PROBE_TITLE = "marble-probe"  # the pick's probe sessions are not the maintainer's
NUDGE = ("The model gave no answer for {minutes} minutes. Continue the step {bead} on your hook. "
         "When you finish, close the bead as its description says.")


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def last_write(since):
    """The newest part of an assistant message (a streamed answer, a tool call)
    in the maintainer's OpenCode sessions after since, or None. Only parts
    count: a nudge's interrupt updates the hung message itself (its error is
    MessageAbortedError), and that is not an answer."""
    if not OPENCODE_DB.exists():
        return None
    ms = int(since.timestamp() * 1000)
    db = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=20)
    try:
        newest = db.execute("""
            select max(p.time_updated) from part p join message m on m.id = p.message_id
              join session s on s.id = p.session_id
             where s.directory = ? and coalesce(s.title, '') != ? and p.time_updated >= ?
               and json_extract(m.data, '$.role') = 'assistant'""",
            (str(CITY), PROBE_TITLE, ms)).fetchone()[0]
    finally:
        db.close()
    return datetime.fromtimestamp(newest / 1000, timezone.utc) if newest else None


def sessions():
    listing = json.loads(run("gc", "session", "list", "--json", "--template", "maintainer") or "{}")
    return [s["id"] for s in listing.get("sessions") or [] if not s.get("closed")]


def nudge(step, count, now):
    text = NUDGE.format(minutes=MINUTES, bead=step["id"])
    target = (sessions() or ["maintainer"])[0]
    try:
        run("gc", "session", "submit", target, text, "--intent", "interrupt_now")
        sent = f"Nudge {count} of {NUDGES} sent to {target}"
    except subprocess.CalledProcessError as e:  # the count goes on: the step still ends in time
        sent = f"Nudge {count} of {NUDGES} not sent to {target}: {(e.stderr or '').strip()[-200:]}"
    run("bd", "update", step["id"], "--set-metadata", f"marble.nudges={count}",
        "--set-metadata", f"marble.nudged_at={now.isoformat(timespec='seconds')}",
        "--append-notes", f"{now:%H:%M} UTC: the model was quiet for {MINUTES} minutes. {sent}.")
    return sent


def end_model_work(step, root, name, now, stalled=None):
    """Stop the model, undo what it left, close the pass's model steps. stalled:
    the step that ended the pass's model work before, if any."""
    for sid in sessions():
        run("gc", "session", "close", sid)
    root_meta = [] if stalled else [f"marble.stalled={name}"]
    if step["metadata"].get("marble.change"):
        receipt_bead = step["metadata"].get("marble.worktree_receipt")
        try:
            if not receipt_bead:
                raise RuntimeError("the apply step has no native worktree receipt")
            sys.path.insert(0, str(CITY / "assets" / "steps"))
            from native_worktree import read_receipt, verify, verify_identity  # noqa: E402
            # The receipt was published during prepare, in that step's pass
            # directory. stall-watch runs in the stall pass, so look there
            # explicitly instead of in the current MARBLE_PASS_DIR.
            pass_dir = step["metadata"].get("marble.worktree_pass")
            if not pass_dir:
                raise RuntimeError("the apply step has no native worktree pass")
            # The prepare pass hands on either its full directory or its root
            # bead id; both name the same receipt directory.
            pass_dir = Path(pass_dir)
            if not pass_dir.is_absolute():
                pass_dir = PASSES / pass_dir
            receipt = read_receipt(receipt_bead, pass_dir=pass_dir)
            repo = receipt_repo(pass_dir)
            verify_identity(receipt, bead_id=receipt_bead, repo=repo)
            verify(receipt=receipt, repo=repo)
            undo = f"The worktree {receipt['path']} still matches its native receipt; no file was removed"
        except Exception as e:
            # A missing or unreadable receipt is a handoff problem, not proof
            # that the model stalled. Preserve the worktree and say so.
            undo = (f"The worktree receipt could not be verified ({str(e)[:200]}); "
                    "no file was removed and the pass still needs human review")
    else:
        pass_dir = PASSES / root
        classify = pass_dir / "classify.json"
        if classify.exists():
            classify.replace(pass_dir / "classify.stalled.json")
        classify.write_text('{"changes": []}\n')
        undo = "classify.json now plans no change (the model's file is classify.stalled.json)"
    why = f"the model stopped answering in {stalled or name}"
    gave = "" if stalled else f" It gave no answer for {MINUTES} minutes after {NUDGES} nudges."
    note = f"{now:%H:%M} UTC: {why}.{gave} {undo}. The pass does no more model work."
    args = ["bd", "update", root, "--append-notes", note]
    for kv in root_meta:
        args += ["--set-metadata", kv]
    run(*args)
    run("bd", "update", step["id"], "--set-metadata", "gc.outcome=skipped", "--append-notes", note)
    run("bd", "close", step["id"], "--reason", f"Ended: {why}")
    skip_model_steps(root, why)
    return note


def main():
    now = datetime.now(timezone.utc)
    steps = []
    # A step in progress, and a ready one: a model that stops answering at the
    # session's first call never claims its step.
    for listing in (["list", "--status", "in_progress"], ["ready"]):
        out = run("bd", *listing, "--json", "--limit", "0",
                  "--metadata-field", "gc.run_target=maintainer").strip()
        steps += json.loads(out) if out else []
    acted = []
    for step in {s["id"]: s for s in steps}.values():
        step["metadata"] = meta = step.get("metadata") or {}
        root = meta.get("gc.root_bead_id")
        if not root:
            continue
        if step.get("started_at"):
            started = parse(step["started_at"])
        elif meta.get("marble.ready_since"):
            started = parse(meta["marble.ready_since"])
        else:  # the watch counts a ready step's quiet time from its first look
            run("bd", "update", step["id"], "--set-metadata",
                f"marble.ready_since={now.isoformat(timespec='seconds')}")
            continue
        shown = json.loads(run("bd", "show", root, "--json"))
        shown = shown[0] if isinstance(shown, list) else shown
        if shown.get("status") == "closed":
            continue
        name = f"apply {meta['marble.change']}" if meta.get("marble.change") else "classify"
        nudged = parse(meta["marble.nudged_at"]) if meta.get("marble.nudged_at") else None
        wrote = last_write(started)
        # A nudge counts until the model writes again.
        nudges = int(meta.get("marble.nudges") or 0) if nudged and not (wrote and wrote > nudged) else 0
        quiet_since = max(t for t in (started, wrote, nudged) if t)
        stalled = (shown.get("metadata") or {}).get("marble.stalled")
        if stalled:  # a model step that came ready after the end of the pass's model work
            acted.append(f"{step['id']}: " + end_model_work(step, root, name, now, stalled))
        elif now - quiet_since < QUIET:
            continue
        elif nudges < NUDGES:
            acted.append(f"{step['id']} ({name} of {root}): " + nudge(step, nudges + 1, now))
        else:
            acted.append(f"{step['id']}: " + end_model_work(step, root, name, now))
    for line in acted:
        print(f"stall-watch: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
