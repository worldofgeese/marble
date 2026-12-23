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

A quota stall is different, and it is handled before any nudge (bead
home-manager-832c.10.6). While a provider counts down a long free limit the
model writes nothing, and a nudge cannot reach it, so a quiet step whose peeks
show a long quota retry is moved instead of ended: the watch records the 24
hour block on the pass's root bead in the same shape the pick reads, asks
pick-model.py for the next free candidate (one PROVIDERS list for both), writes
it to /srv/marble/model and closes the stuck session, so the reconciler starts
a new session on that model. The step stays in progress and its next session
finishes it, as it did for pass ma-7j7cp. The bead and
<pass>/quota-recovery.json keep what was stuck, which model was blocked and
what replaced it, so a restarted container reads the same conclusion from the
bead. When every provider is exhausted the pass ends no-free-model and no paid
model is ever chosen (ADR-0003 decision 3).

First, every run, the watch finishes a session close that Gas City left half
done (bead home-manager-832c.11.25). Gas City 1.5.1 closes a session whose
runtime died (dead-runtime, stale-session, stranded-repair) in two writes on
Marble's store: the close's metadata, then the close. When the second write
fails ("waiting for tx update projection: context deadline exceeded") the
session bead stays open in that state, which the reconciler does not know, so it
skips the bead for ever and the bead keeps its pool slot. The runner has one
slot, so runner ma-wisp-pcinij held model-rank ma-u1v4o for 2 h 42 min on
2026-12-01 until a hand-run `gc session close`. Gas City main finishes such a
close itself (cmd/gc/session_reconciler_interrupted_close.go, #2085); 1.5.1
only emits session.unknown_state, "operator or pack recovery required". The
watch is that recovery: a session bead open in one of those states for
INTERRUPTED_GRACE gets `gc session close`, the command Gas City documents for
it, which stops any runtime, closes the bead and releases its work to a new
session, so the step runs again. The step's bead, the event
marble.session.interrupted_close and the order's output record it.

When the watch ends a pass's model work, the probe has gone red: it emits one
homelab.fault for that pass (faults.py, ticket #1105), so an agent looks at
why. The pass's own report still tells Tao what happened.
"""
import hashlib
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
import faults  # noqa: E402
import unit_claims  # noqa: E402
from marble_core.adapters.gc_mail import GcMailNotifier  # noqa: E402
from marble_core.ports.notify import Notice  # noqa: E402

# The steps' notices that could not go out are kept; this watch sends them.
NOTIFIER = GcMailNotifier()
from marble_core.adapters.state_repo import LOCATION as STATE_REPO, MARBLE_SRC  # noqa: E402
from workflows import CITY, deadline, run, skip_model_steps  # noqa: E402

ORDER_TIMEOUT = 120  # orders/stall-watch.toml timeout: every call below shares it
MINUTES = 6  # the longest quiet time of a working model step was about 4 minutes
QUIET = timedelta(minutes=MINUTES)
# Hard wall-clock cap for a single model step (home-manager-832c.11.39): a free
# model that keeps trickling tool calls never hits QUIET and can otherwise jam
# a pass for 8+ hours and block the next scheduled window.
MAX_STEP_MINUTES = 60
MAX_STEP = timedelta(minutes=MAX_STEP_MINUTES)
# One-time steering nudge before MAX_STEP so an active classify session that is
# over-investigating has 20 minutes to write classify.json instead of getting
# killed at 60m with {"changes": []}.
WRAP_UP_MINUTES = 40
WRAP_UP = timedelta(minutes=WRAP_UP_MINUTES)
WRAP_UP_META_KEY = "marble.wrap_up_nudged_at"
WRAP_UP_NUDGE = (
    "Time check: you have used {elapsed} of {budget} minutes on {bead}. "
    "Stop investigating new issues, write /srv/marble/passes/{root}/classify.json "
    "with the verified changes you already have (or {{\"changes\": []}}), "
    "and close {bead} with gc.outcome=pass before the {budget}-minute cap."
)
NUDGES = 2
OPENCODE_DB = Path.home() / ".local/share/opencode/opencode.db"
PASSES = Path("/srv/marble/passes")


def receipt_repo(pass_dir):
    """Clone identity recorded by the prepare pass, or the default clone."""
    identity = Path(pass_dir) / "worktrees" / "receipt-repo"
    return identity.read_text().strip() if identity.exists() else STATE_REPO.clone


CLONE = Path(STATE_REPO.clone)
PROBE_TITLE = "marble-probe"  # the pick's probe sessions are not the maintainer's
NUDGE = ("The model gave no answer for {minutes} minutes. Continue the step {bead} on your hook. "
         "When you finish, close the bead as its description says.")
MODEL_FILE = Path("/srv/marble/model")  # the pick writes it; OpenCode reads it
# A long quota retry as the maintainer's pane shows it. The provider names hours,
# so a short rate limit (seconds) still belongs to the nudge path.
QUOTA_PEEK = re.compile(
    r"free usage (?:limit reached|exceeded)"
    r"|\binsufficient_quota\b|\bexceeded your current quota\b"
    r"|\bretry(?:ing)? in (?:an? )?\d+\s*(?:h|hrs?|hours?)\b", re.I)
# Act on a stuck retry before the 6 minute nudge clock: the model never writes
# again while the provider counts hours down, so a nudge cannot help it.
QUOTA_QUIET = timedelta(minutes=3)
QUOTA_META_KEY = "marble.model_quota"
RECOVERY_META_KEY = "marble.model_recovery"
RECOVERED_AT_KEY = "marble.quota_recovered_at"
RECOVERY_FILE = "quota-recovery.json"
# Close codes Gas City 1.5.1 writes for a session whose runtime is gone and that
# are not states its reconciler knows: Gas City main finishes exactly these as
# releasing closes (interruptedCloseGates, gate closeReleasing). The other codes
# there (duplicate, reconfigured, gc_swept, sleep reasons) can be rolled back,
# so they stay with the operator.
INTERRUPTED_CLOSES = ("dead-runtime", "stale-session", "stranded-repair")
# Let the reconciler finish its own close first: it stamps
# unknown_state_first_seen when it gives up on the row.
INTERRUPTED_GRACE = timedelta(minutes=2)
INTERRUPTED_EVENT = "marble.session.interrupted_close"


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def last_write(since):
    """The newest part of an assistant message (a streamed answer, a tool call)
    in the maintainer's OpenCode sessions after since, or None. Only parts
    count: a nudge's interrupt updates the hung message itself (its error is
    MessageAbortedError), and that is not an answer."""
    if not OPENCODE_DB.exists():  # unknown, not quiet: no step is ended on a missing database
        raise FileNotFoundError(f"no OpenCode database at {OPENCODE_DB}")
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


MODEL_AGENTS = ("maintainer", "scout")


def agent_of(step):
    """The model agent that runs step: its gc.run_target, else the maintainer.
    A scout step's nudge, close or recovery must reach the scout's session."""
    target = (step.get("metadata") or {}).get("gc.run_target")
    return target if target in MODEL_AGENTS else "maintainer"


def sessions(agent="maintainer"):
    listing = json.loads(run("gc", "session", "list", "--json", "--template", agent) or "{}")
    return [s["id"] for s in listing.get("sessions") or [] if not s.get("closed")]


def nudge(step, count, now):
    text = NUDGE.format(minutes=MINUTES, bead=step["id"])
    agent = agent_of(step)
    target = (sessions(agent) or [agent])[0]
    try:
        run("gc", "session", "submit", target, text, "--intent", "interrupt_now")
        sent = f"Nudge {count} of {NUDGES} sent to {target}"
    except subprocess.CalledProcessError as e:  # the count goes on: the step still ends in time
        sent = f"Nudge {count} of {NUDGES} not sent to {target}: {(e.stderr or '').strip()[-200:]}"
    run("gc", "bd", "update", step["id"], "--set-metadata", f"marble.nudges={count}",
        "--set-metadata", f"marble.nudged_at={now.isoformat(timespec='seconds')}",
        "--set-metadata", f"marble.notes={now:%H:%M} UTC: the model was quiet for {MINUTES} minutes. {sent}.")
    return sent


def wrap_up_nudge(step, root, now, elapsed):
    """Send one non-interrupting follow_up nudge when classify nears MAX_STEP."""
    elapsed_m = int(elapsed.total_seconds() // 60)
    text = WRAP_UP_NUDGE.format(elapsed=elapsed_m, budget=MAX_STEP_MINUTES, bead=step["id"], root=root)
    agent = agent_of(step)
    target = (sessions(agent) or [agent])[0]
    try:
        run("gc", "session", "submit", target, text, "--intent", "follow_up")
        sent = f"Wrap-up nudge sent to {target} at {elapsed_m}m"
    except subprocess.CalledProcessError as e:
        sent = f"Wrap-up nudge not sent to {target} at {elapsed_m}m: {(e.stderr or '').strip()[-200:]}"
    run("gc", "bd", "update", step["id"],
        "--set-metadata", f"{WRAP_UP_META_KEY}={now.isoformat(timespec='seconds')}",
        "--set-metadata", f"marble.notes={now:%H:%M} UTC: {sent}.")
    return sent


def classify_check_passed(root):
    """True when <pass>/classify-check.json passed for the current classify.json."""
    pass_dir = PASSES / root
    plan = pass_dir / "classify.json"
    check = pass_dir / "classify-check.json"
    if not (plan.exists() and check.exists()):
        return False
    try:
        data = json.loads(check.read_text())
        if not (isinstance(data, dict) and data.get("ok") is True and not data.get("problems")):
            return False
        expected = data.get("plan_sha256")
        if expected:
            actual = hashlib.sha256(plan.read_bytes()).hexdigest()
            if actual != expected:
                return False
        return True
    except (OSError, ValueError):
        return False


def finish_checked_classify(step, root, now, reason):
    """Close a classify step whose classify-check.json already passed."""
    for sid in sessions(agent_of(step)):
        run("gc", "session", "close", sid)
    note = (f"{now:%H:%M} UTC: classify-check.json already passed for {root}, but the model "
            f"did not close {step['id']} ({reason}). Closed the session and step bead so the "
            "pass can advance with the verified classify.json.")
    run("gc", "bd", "update", root, "--set-metadata", f"marble.notes={note}")
    run("gc", "bd", "update", step["id"], "--set-metadata", "gc.outcome=pass", "--set-metadata", f"marble.notes={note}")
    run("gc", "bd", "close", step["id"], "--reason", f"Completed: {reason}")
    return note


def end_model_work(step, root, name, now, stalled=None, reason=None):
    """Stop the model, undo what it left, close the pass's model steps. stalled:
    the step that ended the pass's model work before, if any."""
    for sid in sessions(agent_of(step)):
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
            # A change in both lanes once Marble's clone is its own (ADR-0015
            # step 5) also has the Marble side's worktree: check it the same way.
            marble_bead = step["metadata"].get("marble.marble_worktree_bead")
            if marble_bead:
                marble = read_receipt(marble_bead, pass_dir=pass_dir)
                verify_identity(marble, bead_id=marble_bead, repo=MARBLE_SRC)
                verify(receipt=marble, repo=MARBLE_SRC)
                undo = (f"The worktrees {receipt['path']} and {marble['path']} still match their "
                        "native receipts; no file was removed")
        except Exception as e:
            # A missing or unreadable receipt is a handoff problem, not proof
            # that the model stalled. Preserve the worktree and say so.
            undo = (f"The worktree receipt could not be verified ({str(e)[:200]}); "
                    "no file was removed and the pass still needs human review")
    else:
        pass_dir = PASSES / root
        if pass_dir.is_dir():
            classify = pass_dir / "classify.json"
            if classify.exists():
                classify.replace(pass_dir / "classify.stalled.json")
            classify.write_text('{"changes": []}\n')
            undo = "classify.json now plans no change (the model's file is classify.stalled.json)"
        else:
            undo = "no pass directory existed for this workflow"
    why = reason or f"the model stopped answering in {stalled or name}"
    gave = "" if (stalled or reason) else f" It gave no answer for {MINUTES} minutes after {NUDGES} nudges."
    note = f"{now:%H:%M} UTC: {why}.{gave} {undo}. The pass does no more model work."
    args = ["gc", "bd", "update", root, "--set-metadata", f"marble.notes={note}"]
    for kv in root_meta:
        args += ["--set-metadata", kv]
    run(*args)
    run("gc", "bd", "update", step["id"], "--set-metadata", "gc.outcome=skipped", "--set-metadata", f"marble.notes={note}")
    run("gc", "bd", "close", step["id"], "--reason", f"Ended: {why}")
    skip_model_steps(root, why)
    if not stalled:  # the probe went red (ticket #1105): wake an agent on it
        faults.emit(run, f"loving-kypris/marble:pass-{root}", f"Marble's pass {root} ended its model work",
                    faults.payload(f"marble-stall-{root}", "pass-stalled", "loving-kypris",
                                   f"marble:pass-{root}", "the pass's own report",
                                   step=step["id"], note=note))
    return note


def model_in_use():
    """The model the running sessions started with: the pick writes this file."""
    try:
        return MODEL_FILE.read_text().strip()
    except OSError:
        return ""


def peek_quota(session_id):
    """The line in a maintainer session's pane that names a long quota retry."""
    try:
        text = run("gc", "session", "peek", session_id, "--lines", "200")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    for line in str(text or "").splitlines():
        if QUOTA_PEEK.search(line):
            return " ".join(line.split())[:200]
    return None


def quota_stuck(agent="maintainer"):
    """(session id, peek line) of the first session stuck on a long quota retry.

    The pane is the only place the retry is visible: a provider counting hours
    down has written no assistant part, so the quiet clock alone would nudge a
    model that cannot answer.
    """
    for sid in sessions(agent):
        line = peek_quota(sid)
        if line:
            return sid, line
    return None


def pick_module():
    """pick-model.py as a module: one PROVIDERS list, one quota shape."""
    steps = CITY / "assets" / "steps"
    if str(steps) not in sys.path:
        sys.path.insert(0, str(steps))
    module = sys.modules.get("marble_pick_model")
    if module is None:
        spec = importlib.util.spec_from_file_location("marble_pick_model", steps / "pick-model.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["marble_pick_model"] = module
        spec.loader.exec_module(module)
    return module


def record_recovery(root, recovery):
    """Append the recovery to <pass>/quota-recovery.json, for the pass's files."""
    try:
        pass_dir = PASSES / root
        pass_dir.mkdir(parents=True, exist_ok=True)
        path = pass_dir / RECOVERY_FILE
        history = json.loads(path.read_text()) if path.exists() else []
        if not isinstance(history, list):
            history = []
        history.append(recovery)
        path.write_text(json.dumps(history, indent=1, sort_keys=True) + "\n")
    except (OSError, ValueError):
        pass  # evidence only; the pass's root bead carries the same facts


def recover_quota(step, root, name, now, session_id, line):
    """Move a session stuck on a long quota retry to the next free model.

    The block is recorded once on the pass's root bead in the 24 hour shape the
    pick reads, the next free candidate from pick-model.py's PROVIDERS is
    written to /srv/marble/model, and the stuck session is closed so the
    reconciler starts a new session on that model. The step stays in progress:
    its next session finishes it, as a new session did for pass ma-7j7cp. The
    root bead and <pass>/quota-recovery.json keep what was stuck, which model
    was blocked and what replaced it, so a restarted container reads the same
    conclusion from the bead. When every provider is exhausted the pass ends
    no-free-model: no paid model is ever chosen (ADR-0003 decision 3).
    """
    shown = json.loads(run("gc", "bd", "show", root, "--json"))
    shown = shown[0] if isinstance(shown, list) else shown
    meta = shown.get("metadata") or {}
    # The file is what the running sessions read; the root bead outlives it, so a
    # container restart still knows which model is blocked.
    blocked = model_in_use() or str(meta.get("marble.model") or "")
    prior = meta.get(RECOVERY_META_KEY)
    if isinstance(prior, str):
        try:
            prior = json.loads(prior)
        except ValueError:
            prior = None
    if (isinstance(prior, dict) and prior.get("step") == step["id"]
            and prior.get("session") == session_id):
        # The same stuck session, seen again by a restarted container: the bead
        # already says what moved. A new session on a new model is a new stall.
        return f"already moved off {prior.get('model')}; {root} records it"
    pick = pick_module()
    plain = pick.ref_of(blocked)  # a gateway route blocks its upstream's id
    provider = plain.split("/", 1)[0] if "/" in plain else ""
    quotas = pick.load_quotas()
    until = None
    if blocked and provider:
        entry = pick.record_quota(provider, blocked, f"QuotaRetry: {line}", session_id)
        quotas[pick.quota_key(provider, blocked)] = entry
        until = entry.get("until")
    replacement, _provider, tried = pick.next_free_model(quotas)
    recovery = {"at": now.isoformat(timespec="seconds"), "step": step["id"],
                "session": session_id, "model": blocked, "until": until,
                "replacement": replacement, "line": line, "tried": tried}
    if replacement:
        try:
            pick.use(replacement)  # writes /srv/marble/model, closes the stuck session
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
            recovery["error"] = str(e)[:200]
            for sid in sessions(agent_of(step)):
                run("gc", "session", "close", sid)
    else:
        for sid in sessions(agent_of(step)):
            run("gc", "session", "close", sid)
    record_recovery(root, recovery)
    blocked_note = (f"{blocked} is blocked until {until}." if until
                    else "The model it ran is unknown: no model file and no root marble.model.")
    if replacement:
        note = (f"{now:%H:%M} UTC: {name} was stuck on a long quota retry ({line}). "
                f"{blocked_note} Passes moved to {replacement} and the "
                "stuck session was closed, so a new session starts on it. "
                "What the recovery skipped: " + " ".join(tried))
    else:
        note = (f"{now:%H:%M} UTC: {name} was stuck on a long quota retry ({line}). "
                f"{blocked_note} No free model is left, so the pass "
                "does no more model work. What the recovery skipped: " + " ".join(tried))
    args = ["gc", "bd", "update", root,
            "--set-metadata", f"{RECOVERY_META_KEY}={json.dumps(recovery, sort_keys=True, separators=(',', ':'))}",
            "--set-metadata", f"{RECOVERED_AT_KEY}={recovery['at']}"]
    if until:  # never overwrite a block map with an empty one
        args[4:4] = ["--set-metadata",
                     f"{QUOTA_META_KEY}={json.dumps(quotas, sort_keys=True, separators=(',', ':'))}"]
    args += (["--set-metadata", f"marble.model={replacement}"] if replacement
             else ["--set-metadata", "marble.failure=no-free-model"])
    args += ["--set-metadata", f"marble.notes={note}"]
    run(*args)
    run("gc", "bd", "update", step["id"], "--set-metadata", "marble.nudges=0",
        "--set-metadata", f"{RECOVERED_AT_KEY}={recovery['at']}")
    if not replacement:  # the pass's model work ends here, and its request retries
        end_model_work(step, root, name, now)
    NOTIFIER.send(Notice(f"pass {root} " + ("moved off a quota-blocked model" if replacement
                                            else "has no free model left"),
                         note, False, f"marble-quota-{root}-{(blocked or 'unknown').replace('/', '-')}"))
    return note


def interrupted_closes(now):
    """Open session beads that Gas City left in a close code for INTERRUPTED_GRACE."""
    out = run("gc", "session", "list", "--json").strip()
    data = json.loads(out) if out else {}
    sessions = data.get("sessions") if isinstance(data, dict) else data
    found = []
    for sess in sessions or []:
        meta = sess.get("metadata") or {}
        state = sess.get("state") or meta.get("state")
        if sess.get("closed") or sess.get("status") == "closed" or state not in INTERRUPTED_CLOSES:
            continue
        since = meta.get("unknown_state_first_seen") or sess.get("last_active") or sess.get("updated_at") or sess.get("created_at")
        try:
            if not since or now - parse(since) < INTERRUPTED_GRACE:
                continue
        except ValueError:
            continue
        # Normalise session row to the metadata keys finish_interrupted_closes reads.
        bead = dict(sess)
        bead["metadata"] = {**meta, "state": state, "session_name": sess.get("session_name") or meta.get("session_name")}
        found.append((bead, since))
    return found


def finish_interrupted_closes(now):
    """Close every session bead Gas City left half closed; one line for each."""
    try:
        found = interrupted_closes(now)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return [f"half-closed sessions not read: {str(e)[-200:]}"]
    acted = []
    for bead, since in found:
        meta = bead.get("metadata") or {}
        sid, state = bead["id"], meta["state"]
        name = meta.get("session_name") or sid
        try:
            run("gc", "session", "close", sid)
        except (subprocess.SubprocessError, OSError) as e:  # the next run tries again
            err = (getattr(e, "stderr", None) or str(e)).strip()[-200:]
            acted.append(f"{sid}: {state} close not finished: {err}")
            continue
        note = (f"{now:%H:%M} UTC: session {name} ({sid}) was left open in state {state} "
                f"since {since}, so Gas City's reconciler skipped it and it held its slot. "
                "stall-watch closed it with gc session close, which released its work "
                "to a new session.")
        trigger = meta.get("gc.trigger_bead_id")
        evidence = {"session": sid, "session_name": name, "state": state, "since": since,
                    "closed_at": now.isoformat(timespec="seconds"), "trigger": trigger}
        try:
            run("gc", "event", "emit", INTERRUPTED_EVENT, "--subject", sid, "--message", note,
                "--payload", json.dumps(evidence, sort_keys=True, separators=(",", ":")))
        except (subprocess.SubprocessError, OSError):
            pass  # the order's output and the step's notes keep it
        if trigger:
            try:
                run("gc", "bd", "update", trigger, "--set-metadata", f"marble.notes={note}")
            except (subprocess.SubprocessError, OSError):
                pass
        acted.append(f"{sid}: {note}")
    return acted


def watch_step(step, now):
    """What the watch did about one model step: a list of lines, often empty."""
    acted = []
    step["metadata"] = meta = step.get("metadata") or {}
    root = meta.get("gc.root_bead_id")
    if not root:
        return []
    if step.get("started_at"):
        started = parse(step["started_at"])
    elif meta.get("marble.ready_since"):
        started = parse(meta["marble.ready_since"])
    else:  # the watch counts a ready step's quiet time from its first look
        run("gc", "bd", "update", step["id"], "--set-metadata",
            f"marble.ready_since={now.isoformat(timespec='seconds')}")
        return []
    shown = json.loads(run("gc", "bd", "show", root, "--json"))
    shown = shown[0] if isinstance(shown, list) else shown
    if shown.get("status") == "closed":
        return []
    name = f"apply {meta['marble.change']}" if meta.get("marble.change") else "classify"
    nudged = parse(meta["marble.nudged_at"]) if meta.get("marble.nudged_at") else None
    wrote = last_write(started)
    # A nudge counts until the model writes again.
    nudges = int(meta.get("marble.nudges") or 0) if nudged and not (wrote and wrote > nudged) else 0
    # A finished quota recovery starts the quiet clock again: the new
    # session needs time to start before it can write.
    recovered = parse(meta[RECOVERED_AT_KEY]) if meta.get(RECOVERED_AT_KEY) else None
    quiet_since = max(t for t in (started, wrote, nudged, recovered) if t)
    quiet = now - quiet_since
    elapsed = now - started
    stalled = (shown.get("metadata") or {}).get("marble.stalled")
    is_classify = not meta.get("marble.change")
    if stalled:  # a model step that came ready after the end of the pass's model work
        acted.append(f"{step['id']}: " + end_model_work(step, root, name, now, stalled))
    elif is_classify and classify_check_passed(root) and (quiet >= QUOTA_QUIET or elapsed >= MAX_STEP):
        acted.append(f"{step['id']}: " + finish_checked_classify(
            step, root, now,
            f"elapsed {int(elapsed.total_seconds() // 60)}m, quiet {int(quiet.total_seconds() // 60)}m"))
    elif elapsed >= MAX_STEP:
        acted.append(f"{step['id']}: " + end_model_work(
            step, root, name, now,
            reason=f"exceeded the {MAX_STEP_MINUTES}-minute wall-clock budget in {name}"))
    elif (is_classify and elapsed >= WRAP_UP and not meta.get(WRAP_UP_META_KEY)
          and (PASSES / root).is_dir()):
        acted.append(f"{step['id']} ({name} of {root}): " + wrap_up_nudge(step, root, now, elapsed))
    elif quiet < QUOTA_QUIET:
        return []
    else:
        stuck = quota_stuck(agent_of(step))
        if stuck:  # the provider is counting hours down: move, do not nudge
            acted.append(f"{step['id']}: " + recover_quota(step, root, name, now, *stuck))
        elif quiet < QUIET:
            return []
        elif nudges < NUDGES:
            acted.append(f"{step['id']} ({name} of {root}): " + nudge(step, nudges + 1, now))
        else:
            acted.append(f"{step['id']}: " + end_model_work(step, root, name, now))
    return acted


def main():
    now = datetime.now(timezone.utc)
    acted = finish_interrupted_closes(now)
    try:  # claim beads whose agent died or finished (ticket #1106)
        acted += [f"claim {line}" for line in unit_claims.sweep(now)]
    except unit_claims.ClaimError as e:
        print(f"stall-watch: could not sweep the claim beads: {e}", file=sys.stderr)
    try:
        sent, kept = NOTIFIER.flush()
        if sent or kept:
            acted.append(f"notices: sent {sent} kept, {kept} still waiting")
    except OSError as e:
        print(f"stall-watch: could not flush the notice outbox: {e}", file=sys.stderr)
    steps = []
    # A step in progress, and a ready one: a model that stops answering at the
    # session's first call never claims its step.
    for listing in (["ready", "--status", "in_progress"], ["ready"]):
        for agent in MODEL_AGENTS:
            out = run("gc", *listing, "--json", "--limit", "0",
                      "--metadata-field", f"gc.run_target={agent}").strip()
            steps += json.loads(out) if out else []
    failed = 0
    for step in {s["id"]: s for s in steps}.values():
        # One bad bead (an odd timestamp, a failed bd call) must not stop the
        # sweep for every other step.
        try:
            acted += watch_step(step, now)
        except Exception as e:
            failed += 1
            print(f"stall-watch: {step.get('id')}: {type(e).__name__}: {e}", file=sys.stderr)
    for line in acted:
        print(f"stall-watch: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
