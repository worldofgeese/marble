#!/usr/bin/env python3
"""Write the pass's Report and its Notices (spec: Forgejo issue #27, "Messages";
built in issue #33).

A Report goes to Tao when the pass applied or undid a change, the factory
upgrade (factory-upgrade) included; a pass that
changed nothing sends nothing. A request (marble.request on the root, issue
#35) always sends one: first this step comments the answer and the changes on
the request's issue and closes it only after successful completion. It lists one line per change (class, what
changed, commit link, settle result), each undo with the check that failed,
the files and units it left alone as another agent's claim, the Forgejo issues
opened for new log patterns, the beads the pass filed about the factory
(ADR-0006), every limit the factory widened and every guard file its commits
changed (derived from git, bead home-manager-832c.13.4), and it links
the pass's run page. When the OmniRoute gateway served the pass, it also names
the upstream that answered, from the pick's model-proof.json. Each change's
plan prints under its line, wrapped and capped, so Tao reads the reason without
opening the run page (Forgejo #249).
Reports are silent.

A failing pass is loud when failures start and again whenever the set of
failure causes differs from the previous pass's (bead home-manager-832c.11.35:
ma-e5fhd failed for four new reasons and said nothing because ma-c3510 had
already failed); the same causes again stay quiet. One failure waits a pass:
a transient factory-upgrade failure in a pass that changed nothing, when none
of the last QUIET_WINDOW passes of the same kind failed factory-upgrade
(quiet_failures).
A failed pass always mails
its Report, changed or not. The first pass that works again says so, silently. A pass that ended on a temporary model error, or for
lack of a free model, counts as neither for that streak, but it still mails its
Report, which says plainly that no free model was available and what verify
found (bead home-manager-832c.11.38: run-step.py runs verify and report
without a model).
A pass whose model stopped answering (marble.stalled, set by stall-watch.py,
issue #228) counts as neither too. Its request stays open and runs again, and
its Report, if it sends one, says where the model stopped.
"""
import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path
_ASSETS_DIR = str(Path(__file__).resolve().parents[1])
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
from marble_core.domain import lanes  # noqa: E402
from marble_core.domain import reports as _domain_reports
from marble_core.domain.reports import causes, failing_notice_due

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, clip, done, forgejo, host, sentences  # noqa: E402
import limits  # noqa: E402
import kypris  # noqa: E402
import mother  # noqa: E402
import paphos  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import intake  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "checks"))
import holds as holdlib  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import model_rank  # noqa: E402
import backup_gate  # noqa: E402

RUN_PAGE = f"https://marble.hound-celsius.ts.net/city/marble/runs/{PASS}"
CITY = str(Path(__file__).resolve().parents[2])
QUIET_FAILURES = {"model-temporary", "no-free-model"}
# ADR-0006: a request Marble files against the factory carries this label and its
# own pass id in the body; the Report names what the pass filed from the bead
# store, so the line is derived rather than asserted.
SELF_LABEL = intake.SELF_LABEL
# A plan prints under its change, wrapped and cut after this many lines, so one
# long plan cannot crowd out the rest of the Report.
PLAN_LINES = 6
PLAN_WIDTH = 100
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
from marble_core.adapters.state_repo import MARBLE_SRC, lane_clones, same_clone  # noqa: E402
CLONE = STATE_REPO.clone
# Marble's own clone when it is not the state clone (ADR-0015 step 6), else None.
MARBLE_CLONE = None if same_clone(MARBLE_SRC, CLONE) else MARBLE_SRC
# ADR-0006 invariant 2: a pass that edits a guard is named in its Report. The
# guards are the files that decide what may deploy, settle and undo, the tests,
# the formulas and the ADRs (bead home-manager-832c.13.4). They are kept per
# lane (ADR-0015, marble_core/domain/lanes.py): Marble's own in kypris/marble,
# the state repo's in kypris/openclaw-config. Marble's ADRs are copied to
# marble/docs/adr/ with the split, so both ADR directories are guarded.
MARBLE_GUARD_FILES = tuple(f"marble/city/assets/steps/{name}.py"
                           for name in ("deploy", "push", "plan", "limits", "settle", "undo"))
MARBLE_GUARD_DIRS = ("marble/city/tests/", "marble/city/state_checks/")  # and everything under them
MARBLE_GUARD_GLOBS = (("marble/city/formulas/", ".toml"), ("marble/docs/adr/", ""))  # direct children
STATE_GUARD_FILES = ()
STATE_GUARD_DIRS = ("tests/", "host/tests/")
STATE_GUARD_GLOBS = (("docs/adr/", ""),)
GUARDS = {lanes.MARBLE: (MARBLE_GUARD_FILES, MARBLE_GUARD_DIRS, MARBLE_GUARD_GLOBS),
          lanes.STATE: (STATE_GUARD_FILES, STATE_GUARD_DIRS, STATE_GUARD_GLOBS)}
# Both lanes together, as one repository holds them until ADR-0015 step 6.
GUARD_FILES = MARBLE_GUARD_FILES + STATE_GUARD_FILES
GUARD_DIRS = MARBLE_GUARD_DIRS + STATE_GUARD_DIRS
GUARD_GLOBS = MARBLE_GUARD_GLOBS + STATE_GUARD_GLOBS


def change_plans():
    """Each change's plan, keyed by change ID, from the pass's plan.json."""
    try:
        with (PASS_DIR / "plan.json").open() as f:
            changes = json.load(f).get("changes") or []
    except (OSError, ValueError, AttributeError):
        return {}
    return {c.get("change_id"): c.get("plan") or "" for c in changes if isinstance(c, dict)}


def plan_lines(plan):
    """The plan under its change: indented, wrapped, and capped."""
    rows = []
    for para in str(plan or "").splitlines():
        para = " ".join(para.split())
        if para:
            rows.extend(textwrap.wrap(para, PLAN_WIDTH - 2) or [para])
    if not rows:
        return []
    rows = ["Plan: " + rows[0]] + rows[1:]
    if len(rows) > PLAN_LINES:
        rows = rows[:PLAN_LINES]
        rows[-1] = rows[-1].rstrip() + " …"
    return ["  " + row for row in rows]


def bd_json(*args):
    if args and args[0] == "list":
        fields = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--metadata-field"]
        seen = {}
        meta_args = [a for f in fields for a in ("--metadata-field", f)]
        for st in ("open", "in_progress", "blocked", "closed"):
            out = subprocess.run(["gc", "ready", "--status", st, "--json", "--limit", "0", *meta_args],
                                 cwd=CITY, capture_output=True, text=True, timeout=60, check=True).stdout.strip()
            for b in (json.loads(out) if out else []):
                seen[b["id"]] = b
        return list(seen.values())
    out = subprocess.run(["gc", "bd", *args, "--json"], cwd=CITY, capture_output=True, text=True,
                         timeout=60, check=True).stdout.strip()
    data = json.loads(out) if out else []
    return data if isinstance(data, list) else [data]


def mail(subject, body, loud, key=None):
    """Send one Notice. key overrides the pass-wide dedup key: a pass may send
    more than one loud Notice (a failed undo names its own change)."""
    return _common.notify(subject, body, loud, key or f"marble-report-{PASS}-{'loud' if loud else 'silent'}")


def failing(root_meta, steps, quiet=()):
    """The pass's failures, one line each. quiet names steps to leave out (see
    quiet_failures)."""
    if root_meta.get("marble.failure") in QUIET_FAILURES:
        return []
    # Every failed bead of the pass counts: steps by their marble.step, the
    # rest (a model step, the fan-out's control bead) by their title.
    out = []
    for s in steps:
        m = s.get("metadata") or {}
        if m.get("marble.step") == "freshness" and m.get("gc.outcome") == "pass":
            try:
                errors = int(m.get("marble.freshness_errors", 0))
            except (TypeError, ValueError):
                out.append("freshness: invalid lookup failure count")
            else:
                if errors:
                    out.append(f"freshness: {errors} lookup failures; results are incomplete")
        # Count deploys with undone or undo-failed as failures even if gc.outcome=pass.
        if m.get("marble.step") in ("deploy", "factory-upgrade"):
            res = m.get("marble.result")
            if res in ("undone", "undo-failed"):
                name = m.get("marble.step") or (s.get("title") or s.get("id") or "a bead").strip()
                reason = clip(s.get("close_reason") or "", 160)
                out.append(f"{name}: {reason}" if reason else name)
                continue
        if m.get("gc.outcome") != "fail" or m.get("marble.step") in ("report", "count"):
            continue
        if m.get("marble.step") in quiet:
            continue
        name = m.get("marble.step") or (s.get("title") or s.get("id") or "a bead").strip()
        reason = clip(s.get("close_reason") or "", 160)
        out.append(f"{name}: {reason}" if reason else name)
    return out


# The one retried step whose first transient failure may wait a pass before it
# is loud (bead home-manager-832c.28). Every other step's failure stays loud.
QUIET_FIRST = frozenset({"factory-upgrade"})
# How many earlier counted passes of the same kind must not have failed that
# step: with only the previous one, a failure every other morning (fail, pass,
# fail; or fail, skip, fail) stayed quiet for good.
QUIET_WINDOW = 3
# A bead with one of these left a change behind, whole or in part.
CHANGED_RESULTS = frozenset({"applied", "queued", "undone", "undo-failed"})


def failed_steps(steps):
    """The marble.step of every bead that failed, for any reason or class."""
    out = set()
    for s in steps:
        m = s.get("metadata") or {}
        if m.get("marble.step") and (m.get("gc.outcome") == "fail"
                                     or m.get("marble.result") in ("undone", "undo-failed")):
            out.add(m["marble.step"])
    return out


def changed_anything(steps):
    """True when a bead of the pass applied a change or left part of one: a
    result in CHANGED_RESULTS, an undo, a push, or a failed step with a commit."""
    for s in steps:
        m = s.get("metadata") or {}
        if (m.get("marble.result") in CHANGED_RESULTS or m.get("marble.undo") in ("undone", "undo-failed")
                or m.get("marble.pushed") == "yes"
                or (m.get("gc.outcome") == "fail" and m.get("marble.commit"))):
            return True
    return False


def retried_transients(steps):
    """The steps in QUIET_FIRST whose every failed bead (each attempt and the
    retry's control bead) is transient. None when the pass changed anything."""
    if changed_anything(steps):
        return set()
    out, hard = set(), set()
    for s in steps:
        m = s.get("metadata") or {}
        step = m.get("marble.step")
        if step not in QUIET_FIRST or m.get("gc.outcome") != "fail":
            continue
        (out if m.get("gc.failure_class") == "transient" else hard).add(step)
    return out - hard


def quiet_failures(root_meta, steps, roots=None):
    """(steps to leave out of the loud Notice, steps that repeat one).

    A failure is quiet only when all of these hold (bead home-manager-832c.28):
    the step is factory-upgrade; every failure of it is transient; the pass
    applied no change, whole or in part; and none of the last QUIET_WINDOW
    counted passes of the same kind (gc.var.kind) failed that step at all, for
    any reason or class. Pass gcg-202033 alerted on one slow disk morning: all three
    rehearsal attempts timed out. A failure that alternates its reasons is
    loud the second time. roots: a callable that returns counted_roots(),
    so main() reads them once (bead home-manager-832c.28 L1).

    When an earlier pass cannot be read, nothing is quiet."""
    current = retried_transients(steps)
    if not current:
        return set(), set()
    kind = root_meta.get("gc.var.kind")
    try:
        same = [b for b in (roots or counted_roots)() if (b.get("metadata") or {}).get("gc.var.kind") == kind]
        if not same:
            return current, set()
        window = sorted(same, key=lambda b: b.get("created_at") or "", reverse=True)[:QUIET_WINDOW]
        before = set()
        for root in window:  # newest first; stop once every step has failed before
            before |= failed_steps(bd_json("list", "--all", "--metadata-field",
                                           f"gc.root_bead_id={root['id']}", "--limit", "0"))
            if current <= before:
                break
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"report: cannot read the previous pass, so every failure is loud: {e}", file=sys.stderr)
        return set(), set()
    return current - before, current & before


def failure_reason(root_meta, steps, fails, unanswered=None, stalled=None):
    """Why the pass failed, in one line, for marble.failure_reason on its root
    (bead home-manager-832c.11.20: 10 of 15 failed roots carried only
    marble.failing=yes, so no SLI or watchdog could read a cause), or None.

    The earliest failed step is the cause: in ma-e5fhd prepare failed first
    and the deploy, settle and undo failures after it only follow from it.
    """
    failed = sorted((s for s in steps
                     if (s.get("metadata") or {}).get("gc.outcome") == "fail"
                     and (s.get("metadata") or {}).get("marble.step") not in ("report", "count")),
                    key=lambda s: (not (s.get("close_reason") or (s.get("metadata") or {}).get("gc.failure_reason")),
                                   s.get("closed_at") or "~"))
    early = root_meta.get("marble.failure")
    # The pass ended early (a quiet model failure, or a step that failed and
    # set marble.failure); the step that ended it says why. A request pass with
    # no request (no-request) skipped and failed nothing.
    if early and (early in QUIET_FAILURES or failed):
        why = clip((failed[0] if failed else {}).get("close_reason") or "", 240)
        return f"{early}: {why}" if why else early
    if failed:
        s, m = failed[0], failed[0].get("metadata") or {}
        name = m.get("marble.step") or (s.get("title") or "a bead").strip()
        why = clip(s.get("close_reason") or m.get("gc.failure_reason") or "", 240)
        where = f"{name} ({s['id']})" if s.get("id") else name
        return f"{where}: {why}" if why else where
    if fails:
        return clip(fails[0], 300)
    if unanswered and not stalled:
        return clip(f"report: {unanswered}", 300)
    return None


def settle_note(outcomes):
    """The settle step's outcome, for a change's line: it is the only check."""
    if not outcomes:
        return ""
    if "fail" in outcomes:
        return " Settle: the units did not come up."
    return " Settle: healthy."


def undo_evidence(cid):
    """What the undo step recorded for this change, or {} when it did not run."""
    try:
        return json.loads((PASS_DIR / f"{cid}-undo.json").read_text())
    except (OSError, ValueError):
        return {}


def undo_note(beads, record):
    """(the undo's part of the change's line, whether it broke the old version).

    The undo step's own beads say whether the restored units came up: its
    control bead fails when the check's attempts run out. The evidence file
    says what was restored, which the beads do not carry.
    """
    status = next(((b.get("metadata") or {}).get("marble.undo") for b in beads
                   if (b.get("metadata") or {}).get("marble.undo")), "")
    if status == "undo-failed":
        reason = clip(record.get("reason") or "", 200)
        return (" Undone, but putting the old version back failed"
                + (f": {reason}." if reason else "."), True)
    if status != "undone":
        return "", False
    revert = (record.get("revert") or "")[:9]
    where = f" in {revert}" if revert else ""
    broken = next((b for b in beads if (b.get("metadata") or {}).get("gc.outcome") == "fail"), None)
    if broken:
        reason = clip(broken.get("close_reason") or "", 200)
        return (f" Undone{where}, but the old version is still broken"
                + (f": {reason}." if reason else "."), True)
    return f" Undone{where}, and the old version is healthy.", False


def undo_notice(cid, title, note):
    """The loud Notice a broken undo sends: the change, what came back, and where."""
    mail("a change was undone and is still broken",
         f"Pass {PASS}: {title}.{note} {RUN_PAGE}", loud=True,
         key=f"marble-undo-broken-{PASS}-{cid}")


# cause_key, causes imported from marble_core.domain.reports


def previous_failed():
    return previous_verdict()[0]


def counted_roots():
    """The roots of earlier passes that count for the failing verdict."""
    return [b for b in bd_json("list", "--all", "--metadata-field", "gc.kind=workflow", "--limit", "0")
            if b.get("id") != PASS and (b.get("metadata") or {}).get("gc.outcome")
            and (b.get("metadata") or {}).get("marble.model")
            and not (b.get("metadata") or {}).get("marble.stalled")
            and (b.get("metadata") or {}).get("marble.failure") not in QUIET_FAILURES]


def previous_verdict(roots=None):
    """(whether the last counted pass failed, its failure causes or None when
    it did not record them). roots: as for quiet_failures."""
    roots = (roots or counted_roots)()
    if not roots:
        return False, None
    last = max(roots, key=lambda b: b.get("created_at") or "")["metadata"]
    recorded = last.get("marble.failing_causes")
    try:
        recorded = json.loads(recorded) if isinstance(recorded, str) else recorded
    except ValueError:
        recorded = None
    recorded = sorted(recorded) if isinstance(recorded, list) else None
    # A pass's root can close as pass while one of its steps failed (ma-dgh), so
    # the report step records its own verdict in marble.failing.
    if "marble.failing" in last:
        return last["marble.failing"] == "yes", recorded
    return (last.get("gc.outcome") == "fail" and last.get("marble.failure") not in QUIET_FAILURES), recorded


# failing_notice_due imported from marble_core.domain.reports


def request_title():
    """The request's title for the Report, or "" when request.json is gone or
    broken: answer_request may have closed it, and the Report must still go out."""
    try:
        title = json.loads((PASS_DIR / "request.json").read_text()).get("title", "")
    except (OSError, ValueError, AttributeError) as e:
        print(f"report: cannot read the request title: {e}", file=sys.stderr)
        return ""
    return title if isinstance(title, str) else ""


def answer_request(number, lines, fails, bd=None):
    """Report the request's outcome; leave unsuccessful requests open for retry.

    number is the root's marble.request: an issue number, or the id of a
    `marble-self` bead (assets/intake.py), which is answered and closed in the
    city store the same way an issue is on Forgejo.

    For a marble-self bead that asked for a change (not informational), if
    classify planned no changes (empty changes in both classify.json and plan.json)
    and the answer does not say the request was informational / nothing to do,
    the request stays open for retry (returns an unanswered note).
    """
    bead = intake.is_bead(number)
    bd = bd or (lambda *args: subprocess.run(["gc", "bd", *args], cwd=CITY, capture_output=True, text=True,
                                             timeout=60, check=True))
    try:
        classification = json.loads((PASS_DIR / "classify.json").read_text())
        answer = classification.get("answer") or ""
        classify_changes = classification.get("changes") or []
    except (OSError, ValueError, AttributeError) as e:
        return f"cannot read the request answer: {e}"[:200]
    try:
        plan = json.loads((PASS_DIR / "plan.json").read_text())
        plan_changes = plan.get("changes") or []
    except (OSError, ValueError, AttributeError):
        plan_changes = []

    if not fails and (not isinstance(answer, str) or not answer.strip()):
        return "cannot answer request: the model wrote no answer"
    if not isinstance(answer, str):
        answer = ""  # a failed pass may have no answer, or a broken one

    # For marble-self beads: check if this was a change request with 0 changes
    # and a non-informational answer. If so, leave it open.
    informational = (
        "informational" in answer.lower()
        or "nothing to do" in answer.lower()
        or "nothing needed" in answer.lower()
        or "no change needed" in answer.lower()
        or "nothing needed to be done" in answer.lower()
    )
    no_changes = not classify_changes and not plan_changes
    change_request_bead = bead and no_changes and not informational

    outcome = "could not finish" if fails else "carried out"
    body = [f"Marble {outcome} this request in pass [{PASS}]({RUN_PAGE}).", ""]
    if not fails:
        body += [answer.strip() or "Marble wrote no answer to this request.", ""]
    body += ["Changes:"] + (lines or ["- none"])
    if fails:
        body += ["", "Failed: " + sentences(fails)]
    if DRY_RUN:
        return "request remains open: the pass did not finish" if fails else None
    try:
        if bead:
            bd("comments", "add", str(number), "\n".join(body))
        else:
            forgejo("POST", f"/repos/{REPO}/issues/{number}/comments", {"body": "\n".join(body)})
        if fails:
            return "request remains open: the pass did not finish"
        if change_request_bead:
            # Change request with 0 changes and non-informational answer: stay open
            return "classify planned no changes; request stays open for retry"
        if bead:
            bd("close", str(number), "--reason", f"carried out by pass {PASS}")
        else:
            forgejo("PATCH", f"/repos/{REPO}/issues/{number}", {"state": "closed"})
    except Exception as e:  # the request stays open and runs again
        return f"cannot answer request {intake.name(number)}: {e}"[:200]
    return None


def self_filed_line(pass_id, lister=None):
    """The Report's line for the beads this pass filed against the factory.

    ADR-0006: Marble may file freely, and what it filed is legible -- the
    `marble-self` label and the pass id in the body. The count is read from the
    bead store the pass wrote to, not from a step's own claim, so a pass that
    filed nothing prints nothing and a pass that filed three prints three ids.
    """
    lister = lister or bd_json
    try:
        filed = lister("list", "--all", "--label", SELF_LABEL, "--limit", "0")
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    # The pass id as a whole token: `ma-7j7c` is not a filing of pass `ma-7j7cp`.
    named = re.compile(rf"(?<![\w-]){re.escape(pass_id)}(?![\w-])")
    ids = sorted({b.get("id") for b in filed
                  if isinstance(b, dict) and b.get("id")
                  and b.get("issue_type") != "message"
                  and named.search(b.get("description") or "")})
    if not ids:
        return None
    return f"Self-filed requests: {len(ids)} ({', '.join(ids)})."


def is_guard_file(path):
    """True for a guard of the lane the path is in (a repository path)."""
    files, dirs, globs = GUARDS[lanes.lane(path)]
    return _domain_reports.is_guard_file(path, guard_files=files, guard_dirs=dirs, guard_globs=globs)


def pass_paths(pass_id, repo=None):
    """The files the pass's commits on main changed: every commit tagged
    `Marble-Change: <pass>/...` (deploy, undo, factory steps), from git.

    With no repo, every clone the pass can have committed to: the state clone
    and, once it is a repository of its own (ADR-0015), Marble's.
    """
    if repo is None:
        paths = set()
        for _, clone in lane_clones(CLONE, MARBLE_CLONE or CLONE):
            paths |= pass_paths(pass_id, clone)
        return paths
    subprocess.run(["git", "-C", repo, "fetch", "-q", "origin"], capture_output=True, timeout=60)
    proc = subprocess.run(["git", "-C", repo, "log", "origin/main", "--fixed-strings",
                           f"--grep=Marble-Change: {pass_id}/", "--format=", "--name-only"],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-200:] or f"git log exited {proc.returncode}")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def guard_files_line(pass_id, paths=None):
    """The Report's "Guard files touched" line, derived from git rather than
    asserted by the model (ADR-0006 invariant 2)."""
    try:
        touched = pass_paths(pass_id) if paths is None else set(paths)
    except (subprocess.SubprocessError, OSError, RuntimeError) as e:
        return f"Guard files touched: cannot derive ({clip(str(e), 120)})."
    guards = sorted(p for p in touched if is_guard_file(p))
    return f"Guard files touched: {', '.join(guards)}." if guards else "Guard files touched: none."


def updates_lines(pass_dir):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import floating_updates
    return floating_updates.format_updates_lines(pass_dir)


def holds_lines(pass_dir):
    """The pass's holds: one line each, and the count that can lift (ticket
    home-manager-832c.6.3). Freshness read and judged them; this only reports."""
    try:
        data = json.loads((Path(pass_dir) / "freshness" / "freshness.json").read_text())
    except (OSError, ValueError):
        return []
    held = data.get("holds") if isinstance(data, dict) else None
    held = [h for h in (held or []) if isinstance(h, dict)]
    if not held:
        return []
    return [holdlib.render(h) for h in held] + [holdlib.summary(held)]


def classify_note_lines(pass_dir):
    """What the classify check could not test, from its verdict's notes (a
    hold passed with no freshness data). Shown; it does not fail the pass."""
    try:
        data = json.loads((Path(pass_dir) / "classify-check.json").read_text())
    except (OSError, ValueError):
        return []
    notes = data.get("notes") if isinstance(data, dict) else None
    return [n for n in (notes or []) if isinstance(n, str)]


def freshness_warning_lines(pass_dir):
    """Freshness warnings, such as a local image with no tag (bead
    home-manager-832c.29). They are shown, but they do not fail the pass."""
    try:
        data = json.loads((Path(pass_dir) / "freshness" / "freshness.json").read_text())
    except (OSError, ValueError):
        return []
    warned = data.get("warnings") if isinstance(data, dict) else None
    warned = [w for w in (warned or []) if isinstance(w, str)]
    return [f"Freshness warnings: {'; '.join(warned)}."] if warned else []


def host_lines(pass_dir):
    """The Report's loving-kypris section (bead home-manager-832c.11.21.1), from
    the survey's survey/host.json: containers outside Quadlet and /boot usage."""
    try:
        data = json.loads((Path(pass_dir) / "survey" / "host.json").read_text())
    except (OSError, ValueError):
        data = None
    return kypris.lines(data)


def mother_lines(pass_dir):
    """The Report's mother section (bead home-manager-832c.12.3), from the
    survey's survey/mother.json; a pass without one says mother was not surveyed."""
    try:
        data = json.loads((Path(pass_dir) / "survey" / "mother.json").read_text())
    except (OSError, ValueError):
        data = None
    return mother.lines(data, lambda n: f"{FORGEJO_WEB}/{REPO}/issues/{n}")


def read_restore():
    """The nightly restore-test receipt, read through `ssh host` as the backup
    gate reads it (bead home-manager-832c.8.8.2.1)."""
    return backup_gate.restore_receipt(lambda script, timeout: host(script, timeout=timeout))


def restore_line(read=None):
    """The Report's restore-test line: the receipt's age and verdict, or why it
    could not be read. Never raises: a Report goes out either way."""
    try:
        return backup_gate.restore_line((read or read_restore)())
    except (backup_gate.Unavailable, OSError, ValueError, KeyError, TypeError) as e:
        return f"Restore test: the receipt {backup_gate.RESTORE_PATH} could not be read ({clip(str(e), 200)})."


def paphos_lines(pass_dir):
    """The Report's Paphos section (bead home-manager-832c.12.4.4), from the
    survey's survey/paphos.json; a pass without one says Paphos was not surveyed."""
    try:
        data = json.loads((Path(pass_dir) / "survey" / "paphos.json").read_text())
    except (OSError, ValueError):
        data = None
    return paphos.lines(data, lambda n: f"{FORGEJO_WEB}/{REPO}/issues/{n}")


def served_line(pass_dir):
    """The upstream the gateway named for this pass's model, or None.

    pick-model.py writes model-proof.json after a gateway pick: the response's
    `model` field is the evidence of what actually ran behind the combo.
    """
    try:
        proof = json.loads((pass_dir / "model-proof.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(proof, dict):
        return None
    requested, served = proof.get("requested"), proof.get("served")
    if not isinstance(requested, str) or not isinstance(served, str):
        return None
    return f"Served by {served} (the gateway was asked for {requested})."


def latest_ranking(state=None):
    """The city's current ranking from the model state (model-ranking.json),
    with its movement against ranking.prev.json, or None."""
    state = Path(state or model_rank.STATE)
    try:
        document = json.loads((state / "model-ranking.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("order"), list):
        return None
    try:
        previous = json.loads((state / "ranking.prev.json").read_text())
    except (OSError, ValueError):
        previous = {}
    try:
        movement = model_rank.movement(previous if isinstance(previous, dict) else {}, document)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return dict(document, movement=movement)


def ranking_line(pass_dir, latest=False, state=None):
    """One sentence about the pass's model ranking, or None.

    With latest=True (the maintenance Report), a pass that ranked nothing
    itself names the city's current ranking from the model state instead, with
    the day it was ranked: only model-rank passes write models/ranking.json,
    and model-rank mails nothing, so the Report never showed the ranking (bead
    home-manager-832c.11.34).

    The rank step writes models/ranking.json: the head the combo now leads
    with, how many models changed place since the previous ranking, and how
    many it could not vouch for. Those models still serve — the ranking places
    them last in catalog order rather than dropping them — so the sentence says
    so instead of letting the report imply they were ranked (bead
    home-manager-832c.10.11).
    """
    prefix = ""
    try:
        document = json.loads((Path(pass_dir) / "models" / "ranking.json").read_text())
    except (OSError, ValueError):
        document = latest_ranking(state) if latest else None
        if document is None:
            return None
        prefix = f"Latest model ranking ({document.get('ranked_at') or 'undated'}): "
    if not isinstance(document, dict):
        return None
    counts = document.get("counts") or {}
    movement = document.get("movement") or {}
    head = document.get("head")
    ranked = counts.get("ranked")
    unranked = counts.get("unranked")
    if not head or not isinstance(ranked, int) or not isinstance(unranked, int):
        return None
    tail = f"{unranked} unranked model(s) placed last in catalog order"
    # A model the evidence ranks but providers.json does not admit never serves
    # (bead home-manager-832c.10.18): name it, so a high rank is not read as use.
    outside = [entry.get("ref") for entry in document.get("not_admitted") or []
               if isinstance(entry, dict) and entry.get("status") != "unranked"
               and isinstance(entry.get("ref"), str)]
    if outside:
        shown = ", ".join(outside[:4]) + (f" and {len(outside) - 4} more" if len(outside) > 4 else "")
        tail += (f"; {len(outside)} ranked model(s) not admitted by providers.json, "
                 f"so never in the combo: {shown}")
    if movement.get("changed"):
        moved = movement.get("moved") or 0
        was = movement.get("previousHead")
        line = f"Ranked {ranked} free model(s) and put {head} first"
        if was and was != head:
            line += f" (was {was})"
        return f"{prefix}{line}, {moved} re-ranked; {tail}."
    return f"{prefix}Ranking unchanged: {head} still first of {ranked} ranked model(s); {tail}."


def limits_lines(pass_dir):
    """The Report's "Limits widened" lines, derived rather than asserted.

    The prepare step records the limits the pass runs under in limits.json,
    before a change could deploy a wider one. A pass that planned no change
    records none, so the live city config is read instead. Either way the
    values are the ones the steps actually used, and a knob with no declared
    default is named as not compared instead of guessed (ADR-0006 decision 6).
    """
    try:
        recorded = json.loads((pass_dir / "limits.json").read_text())
    except (OSError, ValueError):
        recorded = None
    if isinstance(recorded, dict) and "error" not in recorded:
        values = recorded
    else:
        try:
            values = limits.snapshot(CITY)
        except (OSError, ValueError, AttributeError, TypeError) as e:
            return [f"Limits widened: cannot derive ({clip(str(e), 120)})."]
    widenings, uncompared = limits.widened(values)
    lines = ["Limits widened:"] + [f"- {knob}: {declared} → {effective}"
                                  for knob, declared, effective in widenings]
    if not widenings:
        lines = ["Limits widened: none."]
    if uncompared:
        lines.append(f"Not compared (no declared default): {limits.describe(uncompared)}.")
    return lines


def quota_recovery_line(root_meta):
    """The Report's line saying a pass moved off a quota-blocked model.

    stall-watch.py records the recovery on the pass's root bead when a running
    session is stuck on a long quota retry (bead home-manager-832c.10.6): what
    was stuck, which model was blocked and what replaced it. A pass with no
    recovery prints nothing.
    """
    raw = root_meta.get("marble.model_recovery")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict) or not raw.get("model"):
        return None
    blocked, replacement, until = raw.get("model"), raw.get("replacement"), raw.get("until")
    if replacement:
        return (f"Moved off a quota-blocked model: {blocked} was blocked until {until}, "
                f"so the pass restarted on {replacement} and the stuck session was closed.")
    return (f"Moved off a quota-blocked model: {blocked} was blocked until {until}, and no free "
            "model was left, so the pass did no more model work.")


def no_model_line(root_meta, steps):
    """The plain line for a pass whose model pick failed, or None."""
    failure = root_meta.get("marble.failure")
    if failure not in QUIET_FAILURES:
        return None
    pick = next((s for s in steps if (s.get("metadata") or {}).get("marble.step") == "pick-model"), {})
    why = clip(pick.get("close_reason") or pick.get("notes") or (pick.get("metadata") or {}).get("marble.notes") or "", 300)
    return (f"No free model was available ({failure}), so the pass ran no model step and "
            "changed nothing." + (f" The pick: {why}" if why else ""))


def preexisting_line(steps):
    """The line naming units and containers that were already failed before the
    pass and that no change touched, from verify's marble.preexisting
    (home-manager-832c.11.32), or None. They did not fail the pass."""
    names = sorted({n.strip() for step in steps
                    if (step.get("metadata") or {}).get("marble.step") == "verify"
                    for n in str((step.get("metadata") or {}).get("marble.preexisting") or "").split(",")
                    if n.strip()})
    if not names:
        return None
    return ("Already failed before the pass began, not caused by it and not failing it: "
            + ", ".join(names) + ".")


def request_failures(steps, fails):
    """Include changes that were dropped or rolled back, not just failed steps."""
    failures = list(fails)
    if any((step.get("metadata") or {}).get("marble.step") == "factory-upgrade"
           and (step.get("metadata") or {}).get("marble.result") == "queued" for step in steps):
        failures.append("factory upgrade: health and rollback outcome not yet confirmed")
    for required in ("plan", "verify"):
        matches = [(step.get("metadata") or {}).get("gc.outcome") for step in steps
                   if (step.get("metadata") or {}).get("marble.step") == required]
        if matches != ["pass"]:
            failures.append(f"{required}: successful completion not confirmed")
    try:
        plan = json.loads((PASS_DIR / "plan.json").read_text())
        dropped = plan["dropped"]
        changes = plan["changes"]
        if not isinstance(dropped, list) or not isinstance(changes, list):
            raise ValueError("changes or dropped changes are not a list")
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get("change_id"), str):
                raise ValueError("planned change has no valid change ID")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        failures.append(f"cannot read the request plan: {e}")
    else:
        failures.extend(f"dropped: {item}" for item in dropped)
        deploys = {}
        for step in steps:
            meta = step.get("metadata") or {}
            if meta.get("marble.step") == "deploy":
                deploys.setdefault(meta.get("marble.change"), []).append(meta.get("marble.result"))
        undone = set()
        for step in steps:
            meta = step.get("metadata") or {}
            if meta.get("marble.step") == "undo" and meta.get("marble.undo") in ("undone", "undo-failed"):
                undone.add(meta.get("marble.change"))
        for change in changes:
            title = change.get("title") or change["change_id"]
            results = deploys.get(change["change_id"], [])
            if results != ["applied"]:
                failures.append(f"{title}: "
                                f"deployment not confirmed ({', '.join(str(r) for r in results) or 'missing'})")
            elif change["change_id"] in undone:
                failures.append(f"{title}: deployment not confirmed (undone)")
    return failures


def deploy_lines(steps):
    """(the Report's change lines, whether the pass changed anything, the
    applied changes whose undo broke as (cid, title, note))."""
    # A retry control bead copies its attempt's marble.result but not its notes:
    # listed beside the attempt it printed '- Not deployed: None' (bead
    # home-manager-832c.12.19, pass ma-73d6k). The attempt speaks for it.
    attempted = {(s.get("metadata") or {}).get("gc.logical_bead_id") for s in steps} - {None}
    deploys = sorted((s for s in steps if (s.get("metadata") or {}).get("marble.step") in ("deploy", "factory-upgrade")
                      and not ((s.get("metadata") or {}).get("gc.kind") == "retry" and s.get("id") in attempted)),
                     key=lambda s: (s.get("metadata") or {}).get("marble.change", ""))
    lines, changed = [], False
    settles, undoes = {}, {}
    for s in steps:
        m = s.get("metadata") or {}
        if m.get("marble.step") == "settle":
            settles.setdefault(m.get("marble.change"), []).append(m.get("gc.outcome"))
        elif m.get("marble.step") == "undo":
            undoes.setdefault(m.get("marble.change"), []).append(s)
    records = {cid: undo_evidence(cid) for cid in undoes}
    plan_of = change_plans()
    broken_undoes = []
    for s in deploys:
        m = s.get("metadata") or {}
        res = m.get("marble.result")
        line = None
        if res in ("applied", "undone", "undo-failed"):
            changed = True
            cid = m.get("marble.change")
            note = ""
            if res == "applied":
                note, broken = undo_note(undoes.get(cid, []), records.get(cid, {}))
                if broken:
                    broken_undoes.append((cid, m.get("marble.title") or cid, note))
                note = note or settle_note(settles.get(cid))
            line = f"- {(s.get('notes') or s.get('close_reason') or '').strip().splitlines()[0]}{note}"
        elif res == "queued":
            changed = True
            line = f"- Pending: {m.get('marble.title') or 'factory upgrade'}; awaiting health confirmation."
        elif res == "skipped":
            why = next((t.strip().splitlines()[0] for t in (s.get("notes"), m.get("marble.notes"), s.get("close_reason"), m.get("marble.title"))
                        if isinstance(t, str) and t.strip()), None)
            line = f"- Not deployed: {why}" if why else None
        if line:
            lines.append(line)
            lines.extend(plan_lines(plan_of.get(m.get("marble.change"))))
    return lines, changed, broken_undoes


def pass_inputs():
    """(the claims context left alone, the log-pattern issues survey opened);
    each empty when its file is missing or broken."""
    try:
        raw = json.loads((PASS_DIR / "context.json").read_text())["claims"]
        # A claims object may name only files or only units: the other is
        # empty, not a KeyError in the Report's own text.
        claims = {"files": [str(f) for f in raw.get("files") or []],
                  "units": [str(u) for u in raw.get("units") or []]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        claims = {"files": [], "units": []}
    try:
        opened = json.loads((PASS_DIR / "survey" / "opened.json").read_text())
    except (OSError, ValueError):
        opened = []
    return claims, opened


def report_body(root_meta, steps, lines, fails, request, unanswered, stalled, no_model,
                recovered, claims, opened, self_filed):
    """The Report's lines, in their order: the pass, the request, the changes,
    what failed, then each section that has something to say."""
    body = [f"Pass {PASS} on {root_meta.get('marble.model', 'no model')}: {RUN_PAGE}", ""]
    if no_model:
        body += [no_model, ""]
    if request:
        title = request_title()
        where = ("a marble-self bead in the city store" if intake.is_bead(request)
                 else f"{FORGEJO_WEB}/{REPO}/issues/{request}")
        body += [f"Request {intake.name(request)}{', ' + title if title else ''}: {where}"
                 + (f" ({unanswered}; it runs again)." if unanswered else ", answered and closed."), ""]
    body += ["Changes:"] + (lines or ["- none"])
    if fails:
        body += ["", "Failed: " + sentences(fails)]
    served = served_line(PASS_DIR)
    if served:
        body += ["", served]
    ranked = ranking_line(PASS_DIR, latest=True)
    if ranked:
        body += ["", ranked]
    preexisting = preexisting_line(steps)
    if preexisting:
        body += ["", preexisting]
    if stalled:
        body += ["", f"The model stopped answering in {stalled}. The pass did no more model work."]
    if recovered:
        body += ["", recovered]
    if claims["files"] or claims["units"]:
        body += ["", "Left alone as another agent's claim: "
                 + " and ".join(filter(None, [("files " if claims["files"] else "") + ", ".join(claims["files"]),
                                              ("units " if claims["units"] else "") + ", ".join(claims["units"])]))
                 + "."]
    if opened:
        body += ["", "New log patterns: " + ", ".join(f"{FORGEJO_WEB}/{REPO}/issues/{n}" for n in opened) + "."]
    if self_filed:
        body += ["", self_filed]
    upd = updates_lines(PASS_DIR)
    if upd:
        body += [""] + upd
    held = holds_lines(PASS_DIR)
    if held:
        body += [""] + held
    warned = freshness_warning_lines(PASS_DIR) + classify_note_lines(PASS_DIR)
    if warned:
        body += [""] + warned
    body += ["", restore_line()]
    body += [""] + host_lines(PASS_DIR)
    body += [""] + mother_lines(PASS_DIR)
    body += [""] + paphos_lines(PASS_DIR)
    body += ["", "Upstream issues and PRs: none."] + limits_lines(PASS_DIR) + [guard_files_line(PASS)]
    return body


def failing_notice(fails, loud, loud_before, previous_causes, again, was_failing, stalled, unanswered):
    """(subject, text, loud, what it is) of the Notice this pass's verdict calls
    for, or None. Pure: main sends it."""
    if failing_notice_due(loud, loud_before, previous_causes):
        if loud_before and again:
            return ("a retried failure repeated", f"Pass {PASS} failed again, and a failure that was quiet "
                    "in the previous pass of its kind came back. " + sentences(fails) + f" {RUN_PAGE}",
                    True, "failing Notice")
        if loud_before:
            return ("passes fail for a new reason", f"Pass {PASS} failed, and not for the previous pass's "
                    "reasons. " + sentences(fails) + f" {RUN_PAGE}", True, "failing Notice")
        return ("passes are failing", f"Pass {PASS} failed. " + sentences(fails) + f" {RUN_PAGE}",
                True, "failing Notice")
    if not fails and was_failing and not stalled and not unanswered:
        return ("passes work again", f"Pass {PASS} ran cleanly after failed passes. {RUN_PAGE}", False,
                "works-again Notice")
    return None


def main():
    root = bd_json("show", PASS)[0]
    root_meta = root.get("metadata") or {}
    steps = bd_json("list", "--all", "--metadata-field", f"gc.root_bead_id={PASS}", "--limit", "0")
    lines, changed, broken_undoes = deploy_lines(steps)
    claims, opened = pass_inputs()
    self_filed = self_filed_line(PASS)
    fails = failing(root_meta, steps)
    recovered = quota_recovery_line(root_meta)
    request = root_meta.get("marble.request")
    stalled = root_meta.get("marble.stalled")
    gave_up = root_meta.get("marble.failure") == "request-gave-up"
    if gave_up:
        # The request step closed the request and sent "request ... stopped";
        # this pass ran nothing else, so there is nothing to answer or report,
        # and no verdict ("passes work again" after the failed runs is false).
        request = None
    if request and stalled:  # no answer: the request runs again
        unanswered = f"the model stopped answering in {stalled}"
    else:
        unanswered = answer_request(request, lines, request_failures(steps, fails)) if request else None

    sent = []
    no_model = no_model_line(root_meta, steps)
    if changed or request or fails or no_model:
        body = report_body(root_meta, steps, lines, fails, request, unanswered, stalled, no_model,
                           recovered, claims, opened, self_filed)
        mail(f"Report for request {intake.name(request)}, pass {PASS}" if request else f"Report for pass {PASS}",
             "\n".join(body), loud=False)
        sent.append("Report")
    read = {}

    def roots():
        if "roots" not in read:
            read["roots"] = counted_roots()
        return read["roots"]

    was_failing, previous_causes = previous_verdict(roots)
    for cid, title, note in broken_undoes:
        undo_notice(cid, title, note)
        sent.append(f"undo Notice for {cid}")
    # Only the failures loud enough count for the Notice and the recorded
    # causes. A pass that failed only quietly recorded no causes, so the same
    # failure in the next pass says "passes are failing".
    quiet, repeated = quiet_failures(root_meta, steps, roots) if fails else (set(), set())
    loud = failing(root_meta, steps, quiet=quiet) if fails else []
    loud_before = was_failing and previous_causes != []
    # The only new causes are a quiet failure of the previous pass that came
    # back: its first Notice already named it, so it is not a new reason.
    new = set(causes(loud)) - set(previous_causes or [])
    again = bool(repeated) and bool(new) and new <= set(causes(failing(
        root_meta, [s for s in steps if (s.get("metadata") or {}).get("marble.step") in repeated])))
    notice = None if gave_up else failing_notice(fails, loud, loud_before, previous_causes, again,
                                                 was_failing, stalled, unanswered)
    if notice:
        subject, text, is_loud, what = notice
        mail(subject, text, loud=is_loud)
        sent.append(what)
    summary = (f"{len([l for l in lines if l.startswith('- ') and not l.startswith('- Not deployed')])} changes reported, "
               f"{len(claims['files'])} claimed files and {len(claims['units'])} claimed units left alone. "
               + (f"Sent: {', '.join(sent)}." if sent else "Nothing to send."))
    if no_model:
        summary = no_model + " " + summary
    if preexisting_line(steps):
        summary += " " + preexisting_line(steps)
    if request:
        summary = (f"Request {intake.name(request)}: " + (unanswered or "answered and closed") + ". ") + summary
    if recovered:
        summary += " " + recovered
    verdict = {"marble.failing": "yes" if fails or (unanswered and not stalled) else "no",
               "marble.failing_causes": json.dumps(causes(loud))}
    reason = failure_reason(root_meta, steps, fails, unanswered, stalled)
    if reason:
        verdict["marble.failure_reason"] = reason
    done("fail" if unanswered and not stalled else "pass", summary, {"marble.sent": ", ".join(sent) or "none"},
         verdict)


if __name__ == "__main__":
    main()
