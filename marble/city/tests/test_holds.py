#!/usr/bin/env python3
"""Holds: the pin that carries its own reason and its own lift (ticket
home-manager-832c.6.3).

A hold is one comment line above the `Image=` it holds, so the record survives
`city-apply` and `podman quadlet install`. These tests cover the line (both
forms, the malformed ones and the missing fields), the compatibility with
`assets/steps/factory-build.py`, which has parsed the Containerfile form since
before holds existed, the reading of the checkout through the unit map, the
evaluation of a lift condition (met, open, and unknown on every failure), the
classify check that must accept a lift and refuse an unjustified hold, and the
Report lines.
"""
import importlib.util
import io
import os
import subprocess
import json
import sys
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
CHECKS = CITY / "assets" / "checks"
STEPS = CITY / "assets" / "steps"
sys.dont_write_bytecode = True
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(CHECKS))

import holds  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


classify = load("classify_holds", CHECKS / "classify.py")
factory_build = load("factory_build_holds", STEPS / "factory-build.py")

ISSUE = "https://paphos.hound-celsius.ts.net/kypris/openclaw-config/issues/281"
GH_ISSUE = "https://github.com/gastownhall/gascity/issues/8161"
STRUCTURED = (f'# marble-hold: radicale.service <4 {ISSUE} '
              'reason="3.9.2 is the last release that reads our config" '
              "lift=issue created=2026-11-30 bead=home-manager-832c.6.5")
LEGACY = f"# marble-hold: opencode <2 {GH_ISSUE}"
RELEASE = (f'# marble-hold: radicale.service <4 {ISSUE} reason="waiting for 4" '
           "lift=release:4.0.0 created=2026-11-30 bead=home-manager-832c.6.5")

UNITS = {
    "radicale.service": {"image": "docker.io/tomsquest/radicale:3.9.2", "files": []},
    "calendar.service": {"image": "localhost/calendar:latest", "files": []},
    "db.service": {"image": "docker.io/library/postgres:16", "files": []},
}


class TestParse(unittest.TestCase):
    """One line, both forms, and what a broken one says."""

    def test_structured_line(self):
        hold = holds.parse_line(STRUCTURED)
        self.assertTrue(hold["ok"])
        self.assertTrue(hold["structured"])
        self.assertEqual(hold["unit"], "radicale.service")
        self.assertEqual(hold["cap"], 4)
        self.assertEqual(hold["url"], ISSUE)
        self.assertEqual(hold["reason"], "3.9.2 is the last release that reads our config")
        self.assertEqual(hold["lift_kind"], "issue")
        self.assertEqual(hold["created"], "2026-11-30")
        self.assertEqual(hold["bead"], "home-manager-832c.6.5")
        self.assertEqual(holds.problems(hold), [])

    def test_legacy_line_still_parses(self):
        hold = holds.parse_line(LEGACY)
        self.assertTrue(hold["ok"])
        self.assertFalse(hold["structured"])
        self.assertEqual((hold["unit"], hold["cap"], hold["url"]), ("opencode", 2, GH_ISSUE))
        self.assertEqual(hold["lift_kind"], "issue")
        self.assertEqual(len(holds.problems(hold)), 4)
        self.assertEqual(holds.problems(hold, allow_legacy=True), [])

    def test_release_lift(self):
        hold = holds.parse_line(RELEASE)
        self.assertEqual(hold["lift_kind"], "release")
        self.assertEqual(hold["release"], "4.0.0")
        self.assertTrue(hold["structured"])

    def test_indented_and_trailing_space(self):
        hold = holds.parse_line("   " + STRUCTURED + "  ")
        self.assertEqual(hold["unit"], "radicale.service")

    def test_not_a_hold(self):
        self.assertIsNone(holds.parse_line("Image=docker.io/tomsquest/radicale:3.9.2"))
        self.assertIsNone(holds.parse_line("# a comment about a hold"))
        self.assertIsNone(holds.parse_line(""))

    def test_malformed_without_release(self):
        hold = holds.parse_line(f"# marble-hold: radicale.service {ISSUE}")
        self.assertFalse(hold["ok"])
        self.assertIn("`<N`", hold["error"])

    def test_each_missing_field_is_named(self):
        cases = {
            "reason": f"# marble-hold: u.service <2 {ISSUE} lift=issue created=2026-11-30 bead=ma-1",
            "lift": f'# marble-hold: u.service <2 {ISSUE} reason="r" created=2026-11-30 bead=ma-1',
            "created": f'# marble-hold: u.service <2 {ISSUE} reason="r" lift=issue bead=ma-1',
            "bead": f'# marble-hold: u.service <2 {ISSUE} reason="r" lift=issue created=2026-11-30',
            "url": '# marble-hold: u.service <2 reason="r" lift=issue created=2026-11-30 bead=ma-1',
        }
        for field, line in cases.items():
            hold = holds.parse_line(line)
            self.assertTrue(hold["ok"], line)
            missing = " ".join(holds.problems(hold))
            self.assertIn(field, missing.lower(), f"{field} missing from {missing!r}")

    def test_a_bad_date_and_a_bad_lift(self):
        bad_date = holds.parse_line(f'# marble-hold: u.service <2 {ISSUE} reason="r" '
                                    "lift=issue created=yesterday bead=ma-1")
        self.assertIn("created=YYYY-MM-DD", " ".join(holds.problems(bad_date)))
        bad_lift = holds.parse_line(f'# marble-hold: u.service <2 {ISSUE} reason="r" '
                                    "lift=whenever created=2026-11-30 bead=ma-1")
        self.assertIn("lift=issue", " ".join(holds.problems(bad_lift)))
        empty_release = holds.parse_line(f'# marble-hold: u.service <2 {ISSUE} reason="r" '
                                         "lift=release: created=2026-11-30 bead=ma-1")
        self.assertIn("release:X.Y.Z", " ".join(holds.problems(empty_release)))


class TestFactoryBuildCompatibility(unittest.TestCase):
    """factory-build.py reads the same line, so the fields may not break it."""

    CONTAINERFILE = """ARG OPENCODE_VERSION=1.19.6
# OpenCode 2's TUI takes no --model, which Gas City's opencode provider passes.
""" + LEGACY + """
RUN fetch opencode.tgz "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-linux-x64.tar.gz"
"""

    def tools(self):
        return [{"tool": "opencode",
                 "current": "1.19.6",
                 "skipped": [{"tag": "v1.19.7"}, {"tag": "v2.0.0"}]}]

    def test_legacy_cap_is_applied(self):
        release = {"assets": [{"name": "opencode-linux-x64.tar.gz",
                               "digest": "sha256:" + "a" * 64}]}
        with patch.object(factory_build, "github", return_value=release):
            bumps, notes = factory_build.bumps(self.CONTAINERFILE, self.tools())
        self.assertEqual(bumps, [("OPENCODE", "1.19.6", "1.19.7", "a" * 64)])
        self.assertTrue(any("held below 2" in n for n in notes), notes)

    def test_structured_fields_do_not_change_the_cap(self):
        """The same line with the fields appended is the same hold to factory-build."""
        structured = (LEGACY + ' reason="no --model in OpenCode 2" lift=issue'
                      " created=2026-11-30 bead=home-manager-832c.6.3")
        text = self.CONTAINERFILE.replace(LEGACY, structured)
        release = {"assets": [{"name": "opencode-linux-x64.tar.gz",
                               "digest": "sha256:" + "b" * 64}]}
        with patch.object(factory_build, "github", return_value=release):
            bumps, notes = factory_build.bumps(text, self.tools())
        self.assertEqual(bumps, [("OPENCODE", "1.19.6", "1.19.7", "b" * 64)])
        self.assertTrue(any("held below 2" in n for n in notes), notes)

    def test_the_shipped_containerfile_hold_is_read_by_both(self):
        text = (CITY.parents[1] / "marble" / "Containerfile").read_text()
        parsed = [holds.parse_line(line) for line in text.splitlines()
                  if holds.MARK in line and "marble-hold:" in line]
        parsed = [p for p in parsed if p]
        self.assertTrue(parsed, "marble/Containerfile carries a hold")
        for hold in parsed:
            self.assertEqual(hold["unit"], "opencode")
            self.assertEqual(hold["cap"], 2)
            self.assertTrue(hold["structured"], "the shipped line carries its fields")
            self.assertEqual(holds.problems(hold), [], "the shipped hold says why and when it lifts")
        # The prefix that factory-build.py reads (see test_structured_fields_do_not_change_the_cap).
        self.assertRegex(text, r"(?m)^# marble-hold: opencode <2\b")


class TestRead(unittest.TestCase):
    """The unit map plus the files: which unit a hold holds, and where."""

    def repo(self, bundle):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "openclaw.quadlets").write_text(bundle)
        return root

    def test_bundle_sections_map_to_units(self):
        root = self.repo(f"""# FileName=radicale
[Container]
{STRUCTURED}
Image=docker.io/tomsquest/radicale:3.9.2
---
# FileName=calendar
[Container]
AutoUpdate=registry
Image=localhost/calendar:latest
---
""")
        found = holds.read(UNITS, root, factory=False)
        self.assertEqual(len(found), 1)
        hold = found[0]
        self.assertEqual(hold["unit"], "radicale.service")
        self.assertEqual(hold["file"], "openclaw.quadlets")
        self.assertTrue(hold["placed"])
        self.assertTrue(hold["known"])
        self.assertEqual(hold["repo"], "docker.io/tomsquest/radicale")

    def test_a_hold_with_no_image_below_it_is_not_placed(self):
        root = self.repo(f"""# FileName=radicale
[Container]
Image=docker.io/tomsquest/radicale:3.9.2
{STRUCTURED}
---
""")
        found = holds.read(UNITS, root, factory=False)
        self.assertEqual(len(found), 1)
        self.assertFalse(found[0]["placed"])

    def test_an_unknown_unit_is_not_known(self):
        root = self.repo("""# FileName=gone
[Container]
# marble-hold: gone.service <2 https://example.test/x reason="r" lift=issue created=2026-11-30 bead=ma-1
Image=example.test/gone:1
---
""")
        found = holds.read(UNITS, root, factory=False)
        self.assertFalse(found[0]["known"])
        self.assertNotIn("repo", found[0])

    def test_units_json_path_and_missing_files(self):
        root = self.repo(f"""# FileName=radicale
[Container]
{STRUCTURED}
Image=docker.io/tomsquest/radicale:3.9.2
---
""")
        path = root / "units.json"
        path.write_text(json.dumps(UNITS))
        self.assertTrue(holds.read(path, root, factory=False)[0]["known"])
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        self.assertEqual(holds.read({}, empty, factory=False), [])

    def test_a_missing_containerfile_fails_loudly(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        with self.assertRaises(holds.MissingContainerfile) as caught:
            holds.read({}, empty)
        self.assertIn("marble/Containerfile", str(caught.exception))

    def factory_repo(self, name):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        repo = root / name
        (repo / "marble").mkdir(parents=True)
        (repo / holds.FACTORY).write_text(LEGACY + "\nFROM scratch\n")
        return repo

    def test_one_repo_reads_the_containerfile_from_the_checkout(self):
        # Today: Marble's clone is the state clone, so the checkout holds it.
        state = self.factory_repo("openclaw-config")
        from marble_core.adapters import state_repo
        with patch.object(state_repo, "LOCATION", state_repo.locate({"MARBLE_STATE_REPO": str(state)})), \
                patch.object(state_repo, "MARBLE_SRC", str(state)):
            found = holds.read({}, state)
        self.assertEqual([h["kind"] for h in found], ["factory"])

    def test_two_repos_read_the_containerfile_from_marbles_clone(self):
        # After ADR-0015 step 6 the state clone has no marble/.
        marble = self.factory_repo("marble")
        state = marble.parent / "openclaw-config"
        state.mkdir()
        (state / "openclaw.quadlets").write_text(f"{STRUCTURED}\nImage=docker.io/tomsquest/radicale:3.9.2\n")
        from marble_core.adapters import state_repo
        with patch.object(state_repo, "LOCATION", state_repo.locate({"MARBLE_STATE_REPO": str(state)})), \
                patch.object(state_repo, "MARBLE_SRC", str(marble)):
            found = holds.read(UNITS, state)
            self.assertEqual(sorted(h["kind"] for h in found), ["factory", "unit"])
            self.assertEqual(holds.read({}, state, factory_root=marble)[-1]["file"], holds.FACTORY)
            (marble / holds.FACTORY).unlink()
            with self.assertRaises(holds.MissingContainerfile):
                holds.read(UNITS, state)

    def test_standalone_quadlet_and_systemd_unit(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "radicale.container").write_text(f"[Container]\n{STRUCTURED}\nImage=x:1\n")
        (root / "systemd" / "user").mkdir(parents=True)
        (root / "systemd" / "user" / "calendar.service").write_text(
            "# marble-hold: calendar.service <2 https://example.test/x reason=\"r\" "
            "lift=issue created=2026-11-30 bead=ma-1\nExecStart=/bin/true\n")
        found = {h["unit"]: h for h in holds.read(UNITS, root, factory=False)}
        self.assertEqual(set(found), {"radicale.service", "calendar.service"})
        self.assertEqual(found["calendar.service"]["file"], "systemd/user/calendar.service")


class TestEvaluate(unittest.TestCase):
    """met, open, and unknown on every failure: a failed lookup never lifts."""

    def hold(self, line=STRUCTURED):
        return holds.parse_line(line)

    def test_closed_issue_is_met(self):
        hold = self.hold()
        states = {ISSUE: "closed"}
        self.assertEqual(holds.evaluate(hold, issues=states), "met")

    def test_open_issue_is_not_met(self):
        self.assertEqual(holds.evaluate(self.hold(), issues={ISSUE: "open"}), "open")

    def test_api_failure_is_unknown(self):
        def dead(*_args):
            raise urllib.error.URLError("connection refused")
        self.assertEqual(holds.issue_state(ISSUE, get=dead), "unknown")
        self.assertNotEqual(holds.evaluate(self.hold(), issues={ISSUE: "unknown"}), "met")

    def test_missing_token_is_unknown(self):
        def no_token(*_args):
            raise FileNotFoundError("/run/secrets/marble_forgejo_token")
        self.assertEqual(holds.issue_state(ISSUE, get=no_token), "unknown")

    def test_http_error_and_garbage_are_unknown(self):
        def not_found(*_args):
            raise urllib.error.HTTPError(ISSUE, 404, "Not Found", {}, io.BytesIO(b""))
        self.assertEqual(holds.issue_state(ISSUE, get=not_found), "unknown")
        self.assertEqual(holds.issue_state(ISSUE, get=lambda *a: {"state": "merged"}), "unknown")
        self.assertEqual(holds.issue_state("https://example.test/x", get=lambda *a: {}), "unknown")

    def test_an_unreadable_hold_is_unknown(self):
        self.assertEqual(holds.evaluate({}), "unknown")
        self.assertEqual(holds.evaluate({"lift_kind": "issue"}), "unknown")

    def test_release_met_and_open(self):
        hold = self.hold(RELEASE)
        hold["repo"] = "docker.io/tomsquest/radicale"
        self.assertEqual(holds.evaluate(hold, tags={hold["repo"]: ["3.9.2", "4.0.0"]}), "met")
        self.assertEqual(holds.evaluate(hold, tags={hold["repo"]: ["3.9.2"]}), "open")
        self.assertEqual(holds.evaluate(hold, tags={}), "unknown")

    def test_a_major_only_tag_never_lifts_a_version_hold(self):
        self.assertFalse(holds.released("2.0.0", ["16-alpine"]))
        self.assertFalse(holds.released("4.0.0", []))
        self.assertTrue(holds.released("4.0.0", ["4.0.1"]))
        self.assertFalse(holds.released("4.0.0", ["3.9.9"]))

    def test_repos_needed_lists_only_release_lifts(self):
        found = [self.hold(), self.hold(RELEASE)]
        found[1]["repo"] = "docker.io/tomsquest/radicale"
        self.assertEqual(holds.repos_needed(found), ["docker.io/tomsquest/radicale"])

    def test_lookup_issues_dedupes_and_never_raises(self):
        calls = []

        def get(url, token):
            calls.append(url)
            return {"state": "closed"}
        states = holds.lookup_issues([self.hold(), self.hold()], get=get)
        self.assertEqual(len(calls), 1)
        self.assertEqual(states, {ISSUE: "closed"})


def publish(working, upstream):
    """Make `working` a clone whose origin/main carries its files: the classify
    check reads plan paths from origin/main (bead home-manager-832c.11.38)."""
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    for args in (["init", "-q", "--bare", "-b", "main", str(upstream)],
                 ["-C", str(working), "init", "-q", "-b", "main"],
                 ["-C", str(working), "add", "-A"],
                 ["-C", str(working), "commit", "-q", "-m", "files"],
                 ["-C", str(working), "remote", "add", "origin", str(upstream)],
                 ["-C", str(working), "push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", *args], check=True, capture_output=True, env=env)


class TestClassify(unittest.TestCase):
    """The check must accept a lift, and still refuse an unjustified hold."""

    def plan(self, changes):
        return {"changes": changes}

    def lift(self):
        return {"class": "hold",
                "title": "Lift the radicale hold",
                "plan": f"The hold's lift condition is met: {ISSUE} is closed. Remove the "
                        f"`{STRUCTURED}` comment above Image= and restore `AutoUpdate=registry`, "
                        "which puts the unit back on its floating tag.",
                "check": "podman healthcheck run radicale",
                "files": ["openclaw.quadlets"],
                "units": ["radicale.service"]}

    def run_check(self, plan, units=None, repo=None):
        """Run the check over this plan the way Gas City does: MARBLE_PASS_DIR."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        pass_dir = root / "pass"
        pass_dir.mkdir()
        (pass_dir / "units.json").write_text(json.dumps(units or UNITS))
        (pass_dir / "context.json").write_text(json.dumps({"claims": {"files": [], "units": []}}))
        (pass_dir / "classify.json").write_text(json.dumps(plan))
        # Test owner-directed hold validation independently of automatic commissioning.
        import hashlib
        request = b'{"number":42}'
        (pass_dir / "request.json").write_bytes(request)
        (pass_dir / "request-origin.json").write_text(json.dumps({
            "origin": "forgejo", "pass": pass_dir.name, "digest": hashlib.sha256(request).hexdigest()}))
        working = repo if repo is not None else root / "repo"
        working.mkdir(parents=True, exist_ok=True)
        (working / "openclaw.quadlets").write_text("# FileName=radicale\n[Container]\n")
        factory = working / holds.FACTORY
        if not factory.exists():  # holds.read fails loudly without Marble's Containerfile
            factory.parent.mkdir(parents=True, exist_ok=True)
            factory.write_text("FROM scratch\n")
        publish(working, root / "upstream.git")
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"MARBLE_PASS_DIR": str(pass_dir)}), \
                patch.object(classify, "REPO", working), \
                patch.object(classify, "CITY", root / "city"), \
                redirect_stdout(out), redirect_stderr(err):
            code = classify.main()
        verdict = pass_dir / "classify-check.json"
        return code, (json.loads(verdict.read_text()) if verdict.exists() else None), out.getvalue()

    def test_a_lift_is_accepted(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        (repo / "openclaw.quadlets").write_text("# FileName=radicale\n[Container]\n")
        code, verdict, out = self.run_check(self.plan([self.lift()]), repo=repo)
        self.assertEqual(code, 0, out)
        self.assertTrue(verdict["ok"], verdict)

    def test_a_new_hold_with_the_fields_is_accepted(self):
        change = {"class": "hold",
                  "title": "Hold radicale below 4",
                  "plan": f"Add `{STRUCTURED}` above Image= and remove `AutoUpdate=registry`, "
                          f"because 3.9.2 is the last release that reads our config; it lifts when "
                          f"{ISSUE} closes.",
                  "check": "podman healthcheck run radicale",
                  "files": ["openclaw.quadlets"],
                  "units": ["radicale.service"]}
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        (repo / "openclaw.quadlets").write_text("# FileName=radicale\n[Container]\n")
        code, verdict, out = self.run_check(self.plan([change]), repo=repo)
        self.assertEqual(code, 0, out)
        self.assertTrue(verdict["ok"], verdict)

    def test_a_hold_with_no_reason_is_refused(self):
        change = {"class": "hold",
                  "title": "Hold radicale",
                  "plan": f"Add `# marble-hold: radicale.service <4 {ISSUE}` above Image= and "
                          "remove `AutoUpdate=`.",
                  "check": "podman healthcheck run radicale",
                  "files": ["openclaw.quadlets"],
                  "units": ["radicale.service"]}
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        (repo / "openclaw.quadlets").write_text("# FileName=radicale\n[Container]\n")
        code, verdict, out = self.run_check(self.plan([change]), repo=repo)
        self.assertEqual(code, 1, out)
        self.assertFalse(verdict["ok"])
        self.assertTrue(any("reason" in p for p in verdict["problems"]), verdict["problems"])
        self.assertTrue(any("lift" in p for p in verdict["problems"]), verdict["problems"])

    def test_a_hold_on_a_unit_that_does_not_exist_is_refused(self):
        change = {"class": "hold",
                  "title": "Hold a ghost",
                  "plan": f'Add `# marble-hold: ghost.service <4 {ISSUE} reason="r" '
                          "lift=issue created=2026-11-30 bead=ma-1` above Image= and remove "
                          "`AutoUpdate=`.",
                  "check": "podman healthcheck run ghost",
                  "files": ["openclaw.quadlets"],
                  "units": ["ghost.service"]}
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        (repo / "openclaw.quadlets").write_text("# FileName=radicale\n[Container]\n")
        code, verdict, out = self.run_check(self.plan([change]), repo=repo)
        self.assertEqual(code, 1, out)
        self.assertTrue(any("ghost.service" in p for p in verdict["problems"]),
                        verdict["problems"])

    def test_the_repositorys_own_legacy_line_may_be_quoted(self):
        """The legacy line the checkout carries passes the hold-line rule; the plan is
        still refused, because no plan changes marble/Containerfile whatever its class
        (plan.py dropped it before; bead home-manager-832c.6.7 made it the check's
        refusal). The factory steps own that file and its holds."""
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        (repo / "marble").mkdir()
        (repo / "marble" / "Containerfile").write_text(LEGACY + "\n")
        self.assertIn(LEGACY.strip(), holds.known_lines(repo))
        change = {"class": "factory",
                  "title": "Lift the OpenCode hold",
                  "plan": f"The hold's lift condition is met: {GH_ISSUE} is closed. Remove "
                          f"`{LEGACY}`.",
                  "check": "podman healthcheck run marble",
                  "files": ["marble/Containerfile"],
                  "units": ["marble.service"]}
        code, verdict, out = self.run_check(
            self.plan([change]), units={**UNITS, "marble.service": {"image": "localhost/marble:latest"}},
            repo=repo)
        self.assertEqual(code, classify.EX_REFUSED, out)
        self.assertEqual(len(verdict["problems"]), 1, verdict)
        self.assertIn("whatever its class", verdict["problems"][0])
        self.assertEqual(classify.hold_problems(change, UNITS, repo), [])


class TestRender(unittest.TestCase):
    """One line per hold, and the count line the Report prints."""

    def test_render_names_unit_reason_condition_and_state(self):
        hold = holds.parse_line(STRUCTURED)
        hold["condition"] = "open"
        line = holds.render(hold)
        self.assertIn("radicale.service held below 4", line)
        self.assertIn("last release that reads our config", line)
        self.assertIn(f"Lifts when {ISSUE} closes", line)
        self.assertIn("still held", line)
        hold["condition"] = "met"
        self.assertIn("lift condition met", holds.render(hold))
        hold["condition"] = "unknown"
        self.assertIn("condition unknown", holds.render(hold))

    def test_render_release_lift(self):
        hold = holds.parse_line(RELEASE)
        hold["condition"] = "met"
        self.assertIn("Lifts when 4.0.0 is released", holds.render(hold))

    def test_summary_counts_met_holds(self):
        met = holds.parse_line(STRUCTURED)
        met["condition"] = "met"
        held = holds.parse_line(LEGACY)
        held["condition"] = "unknown"
        self.assertEqual(holds.summary([met, held]), "Holds: 2, 1 with a met lift condition.")
        self.assertEqual(holds.summary([]), "Holds: 0, 0 with a met lift condition.")


class TestReportLines(unittest.TestCase):
    """report.py reads what freshness judged, and says nothing when there is nothing."""

    def report(self):
        return load("report_holds", STEPS / "report.py")

    def test_holds_lines(self):
        report = self.report()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "freshness").mkdir()
        hold = holds.parse_line(STRUCTURED)
        hold["condition"] = "met"
        (root / "freshness" / "freshness.json").write_text(json.dumps({"holds": [hold]}))
        lines = report.holds_lines(root)
        self.assertEqual(len(lines), 2)
        self.assertIn("radicale.service held below 4", lines[0])
        self.assertEqual(lines[1], "Holds: 1, 1 with a met lift condition.")

    def test_no_file_and_no_holds(self):
        report = self.report()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.assertEqual(report.holds_lines(root), [])
        (root / "freshness").mkdir()
        (root / "freshness" / "freshness.json").write_text(json.dumps({"holds": []}))
        self.assertEqual(report.holds_lines(root), [])
        (root / "freshness" / "freshness.json").write_text("not json")
        self.assertEqual(report.holds_lines(root), [])
        (root / "freshness" / "freshness.json").write_text(json.dumps([]))
        self.assertEqual(report.holds_lines(root), [])


class TestPassOrder(unittest.TestCase):
    """freshness reads units.json for the holds, and context writes it (ticket
    home-manager-832c.6.6: freshness ran first, so no hold was ever checked
    against the map). Pin the order in the maintenance-pass formula."""

    @classmethod
    def setUpClass(cls):
        import tomllib
        formula = tomllib.loads((CITY / "formulas" / "maintenance-pass.toml").read_text())
        cls.needs = {step["id"]: step.get("needs", []) for step in formula["steps"]}

    def ancestors(self, step):
        seen, todo = set(), list(self.needs[step])
        while todo:
            need = todo.pop()
            if need not in seen:
                seen.add(need)
                todo.extend(self.needs[need])
        return seen

    def test_freshness_runs_after_context(self):
        self.assertEqual(self.needs["freshness"], ["context"])
        self.assertIn("context", self.ancestors("freshness"))

    def test_context_does_not_wait_for_freshness(self):
        self.assertNotIn("freshness", self.ancestors("context"))
        self.assertIn("survey", self.ancestors("context"))

    def test_classify_reads_both(self):
        self.assertEqual(set(self.needs["classify"]), {"context", "freshness"})


if __name__ == "__main__":
    unittest.main()
