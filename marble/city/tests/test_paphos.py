#!/usr/bin/env python3
"""Tests for Paphos's API-only survey (bead home-manager-832c.12.4.4, ADR-0005
decision 4). A fake `get` stands in for the Forgejo and codeberg APIs: the
bodies are the shapes they answered Marble's token on 2026-12-01. Nothing
touches a host or the network.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

import paphos  # noqa: E402
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402

spec = importlib.util.spec_from_file_location("survey_paphos", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)
rspec = importlib.util.spec_from_file_location("report_paphos", STEPS / "report.py")
report = importlib.util.module_from_spec(rspec)
rspec.loader.exec_module(report)

NOW = paphos.parse_time("2026-12-01T11:50:00Z")
HEALTHZ = {"status": "pass", "description": "Forgejo: Beyond coding. We Forge.",
           "checks": {"cache:ping": [{"status": "pass"}], "database:ping": [{"status": "pass"}]}}
RELEASES = [{"tag_name": t, "draft": False, "prerelease": p} for t, p in (
    ("v18.0.0-rc1", True), ("v17.0.2", False), ("v15.0.12", False), ("v17.0.1", False),
    ("v16.0.7", False))]
REPOS = {"ok": True, "data": [
    {"full_name": "kypris/kypris-workspace", "size": 334617},
    {"full_name": "kypris/mythras-chargen", "size": 60581},
    {"full_name": "kypris/marble-jsonl-archive", "size": 17978, "private": True},
    {"full_name": "kypris/openclaw-config", "size": 13005},
    {"full_name": "kypris/tarot-api", "size": 1703}]}
COMMITS = [{"sha": "abc", "created": "2026-12-01T09:04:16Z",
            "commit": {"committer": {"date": "2026-12-01T09:04:16Z"},
                       "message": "backup 2026-12-01T09:04:16Z: exported=2/2 records=1877"}}]
STATE = {"last_logged_mode": "push", "consecutive_push_failures": 0,
         "last_push_at": "2026-12-01T09:04:21Z"}
TOKEN = ("/run/secrets/marble_forgejo_token", "Marble's write token")


def forgejo(version="17.0.2", health=(200, HEALTHZ), releases=(200, RELEASES), commits=COMMITS,
            down=False):
    calls = []

    def get(url, token, timeout):
        calls.append((url, token))
        assert timeout <= paphos.RELEASES_TIMEOUT
        if down:
            return None, None, "URLError: [Errno -2] Name or service not known"
        if url == paphos.WEB + "/api/healthz":
            return (*health, None)
        if url == paphos.RELEASES:
            return (*releases, None)
        if url == paphos.API + "/version":
            return 200, {"version": version}, None
        if url == paphos.API + "/repos/search?limit=50":
            return 200, REPOS, None
        if url.startswith(paphos.API + f"/repos/{paphos.ARCHIVE}/commits?limit=1"):
            return 200, commits, None
        if url.endswith("/push_mirrors") or url.endswith("/actions/runners"):
            return 403, {"message": "token does not have at least one of required scope(s)"}, None
        return 404, None, None
    return get, calls


def collect(state=STATE, **kw):
    get, calls = forgejo(**kw)
    data = paphos.collect(get, now=NOW, export_state=lambda: state, token=TOKEN)
    return data, calls


class Collect(unittest.TestCase):
    def test_only_gets_and_no_token_off_forgejo(self):
        data, calls = collect()
        self.assertTrue(data["reached"])
        self.assertTrue(all(c["command"].startswith("GET ") for c in data["commands"]))
        for url, token in calls:
            if not url.startswith(paphos.API):
                self.assertIsNone(token, url)  # healthz and codeberg are asked anonymously
        self.assertFalse(any("admin" in url for url, _ in calls))

    def test_parses_the_answers(self):
        data, _ = collect()
        self.assertEqual(data["version"], "17.0.2")
        self.assertEqual(data["latest"], "17.0.2")
        self.assertEqual(data["latest_same_major"], "17.0.2")
        self.assertEqual(data["repos"]["count"], 5)
        self.assertEqual(data["repos"]["size_kb"], 427884)
        self.assertEqual(data["archive"]["last_commit"], "2026-12-01T09:04:16Z")
        self.assertAlmostEqual(data["archive"]["age_s"], 9944, delta=1)
        self.assertEqual(data["checks"]["push_mirrors"], "HTTP 403")
        self.assertNotIn("push_mirrors", data)

    def test_down_stops_at_the_first_request(self):
        data, calls = collect(down=True)
        self.assertFalse(data["reached"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(paphos.findings(data), [])
        self.assertEqual(paphos.unsurveyed(data, "Finding on paphos: "), ("Finding on paphos: ",))
        self.assertIn("not reached", paphos.lines(data)[0])

    def test_budget_skips_rather_than_waits(self):
        ticks = iter(range(0, 10000, 20))
        get, _ = forgejo()
        data = paphos.collect(get, now=NOW, clock=lambda: next(ticks),
                              export_state=lambda: STATE, token=TOKEN)
        self.assertTrue(any(c.get("skipped") == "budget" for c in data["commands"]))
        self.assertIn("skipped (time budget)", paphos.reach_line(data))

    def test_read_token_is_preferred_and_the_fallback_is_named(self):
        with mock.patch.object(paphos.os.path, "exists", return_value=True):
            self.assertEqual(paphos.token_file()[0], paphos.READ_TOKEN)
        with mock.patch.object(paphos.os.path, "exists", return_value=False):
            path, label = paphos.token_file()
        self.assertEqual(path, paphos.WRITE_TOKEN)
        self.assertIn("home-manager-832c.12.4.3", label)


class CollectSsh(unittest.TestCase):
    """The disk and backup probe goes through the ssh adapter."""

    def test_disk_and_backups_are_read(self):
        out = ("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
               "/dev/sda1 100 93 7 93% /\n===BACKUPS===\nforgejo-2026-12-22.zip\n")
        peer = FakeRemotePeer({("paphos", paphos.SSH_PROBE): CommandResult(0, out, "")})
        self.assertEqual(paphos.collect_ssh(peer=peer), {
            "reached": True, "disk_root": {"avail_kb": 7, "used_pct": 93},
            "backups": ["forgejo-2026-12-22.zip"]})
        self.assertEqual(peer.options[0]["timeout"], 10)

    def test_unreachable_or_timed_out_is_not_reached(self):
        for result, error in ((CommandResult(255, "", "ssh: no route\n"), "ssh: no route"),
                              (CommandResult(124, "", ""), "exit 124")):
            with self.subTest(rc=result.rc):
                self.assertEqual(paphos.collect_ssh(peer=FakeRemotePeer(default=result)),
                                 {"reached": False, "error": error})


class Findings(unittest.TestCase):
    def test_healthy_quiet_city_has_none(self):
        # The archive is 2.8 hours old, but the city has pushed nothing newer: a quiet
        # city, not a broken backup (the export commits only when beads change).
        data, _ = collect()
        self.assertEqual(paphos.findings(data), [])
        self.assertEqual(paphos.unsurveyed(data, "T: "), ())

    def test_each_condition(self):
        data, _ = collect(version="17.0.1", health=(503, dict(HEALTHZ, status="fail")),
                          state=dict(STATE, consecutive_push_failures=3,
                                     last_push_at="2026-12-01T11:30:00Z"),
                          commits=[{"commit": {"committer": {"date": "2026-11-30T20:00:00Z"}}}])
        self.assertEqual(paphos.findings(data), [paphos.HEALTH_FAIL, paphos.VERSION_BEHIND,
                                                 paphos.PUSH_FAILING, paphos.PUSH_MISSING,
                                                 paphos.ARCHIVE_OLD])
        self.assertFalse(any(ch.isdigit() for f in paphos.findings(data)
                             for ch in f.replace(str(paphos.ARCHIVE_STALE_HOURS), "")))

    def test_lts_line_is_judged_against_its_own_major(self):
        data, _ = collect(version="15.0.12")
        self.assertEqual(paphos.findings(data), [])
        self.assertIn("latest Forgejo release 17.0.2, behind; latest of its major is 15.0.12",
                      "\n".join(paphos.lines(data)))

    def test_codeberg_down_keeps_the_version_issue_open(self):
        data, _ = collect(version="17.0.1", releases=(None, None))
        self.assertEqual(paphos.findings(data), [])
        self.assertEqual(paphos.unsurveyed(data, "T: "), ("T: " + paphos.VERSION_BEHIND,))
        self.assertIn("latest release unknown", "\n".join(paphos.lines(data)))

    def test_quiet_v2_archive_synced_with_local_head_has_no_findings(self):
        get, _ = forgejo(commits=[{
            "sha": "f650e6335e59e511a5c6ff3b1cd68abfcd03f717",
            "commit": {"committer": {"date": "2026-11-30T20:00:00Z"}},
        }])
        state = dict(STATE, last_push_at="2026-12-01T11:30:00Z", consecutive_push_failures=0)
        data = paphos.collect(
            get, now=NOW, export_state=lambda: state, token=TOKEN,
            local_head=lambda: "f650e6335e59e511a5c6ff3b1cd68abfcd03f717",
        )
        self.assertEqual(paphos.findings(data), [])

    def test_mismatched_local_head_still_reports_push_missing(self):
        get, _ = forgejo(commits=[{
            "sha": "aaaa",
            "commit": {"committer": {"date": "2026-11-30T20:00:00Z"}},
        }])
        state = dict(STATE, last_push_at="2026-12-01T11:30:00Z", consecutive_push_failures=0)
        data = paphos.collect(
            get, now=NOW, export_state=lambda: state, token=TOKEN,
            local_head=lambda: "bbbb",
        )
        self.assertIn(paphos.PUSH_MISSING, paphos.findings(data))
        self.assertIn(paphos.ARCHIVE_OLD, paphos.findings(data))

    def test_unreadable_export_state_keeps_push_issues_open(self):
        data, _ = collect(state=None)
        self.assertEqual(set(paphos.unsurveyed(data, "T: ")),
                         {"T: " + paphos.PUSH_FAILING, "T: " + paphos.PUSH_MISSING})


class Survey(unittest.TestCase):
    def test_findings_become_patterns_with_their_own_title(self):
        get, _ = forgejo(version="17.0.1")
        data, found = survey.survey_paphos(
            lambda: paphos.collect(get, now=NOW, export_state=lambda: STATE, token=TOKEN))
        self.assertEqual([p["pattern"] for p in found], [paphos.VERSION_BEHIND])
        self.assertEqual(found[0]["container"], "paphos")
        self.assertEqual(survey.issue_for(found[0])["title"],
                         "Finding on paphos: " + paphos.VERSION_BEHIND)
        self.assertNotEqual(found[0]["id"], survey.pattern_id("mother", paphos.VERSION_BEHIND))

    def test_collect_exception_does_not_raise(self):
        def boom():
            raise RuntimeError("no network")
        data, found = survey.survey_paphos(boom)
        self.assertFalse(data["reached"])
        self.assertEqual(found, [])
        self.assertEqual(json.loads(survey.reach_metadata(data))["host"], "paphos")

    def test_unreached_paphos_keeps_its_issues_open(self):
        issue = {"number": 9, "state": "open", "title": "Finding on paphos: " + paphos.HEALTH_FAIL,
                 "body": "<!-- marble-pattern: v1:bbbbbbbbbbbbbbbb -->"}
        history = [{"pass": "p", "file": "f", "ids": set()}] * 10 + \
            [{"pass": "old", "file": "g", "ids": {"v1:bbbbbbbbbbbbbbbb"}}]
        data, _ = survey.survey_paphos(lambda: {"host": "paphos", "reached": False, "commands": []})
        kept, _ = survey.stale_actions([issue], [], history,
                                       paphos.unsurveyed(data, survey.PAPHOS_TITLE))
        self.assertEqual(kept, [])


class Lines(unittest.TestCase):
    def test_report_section(self):
        data, _ = collect()
        data["findings"] = []
        out = paphos.lines(data, lambda n: f"https://forgejo/issues/{n}")
        text = "\n".join(out)
        self.assertEqual(out[0], "paphos (Forgejo 17.0.2), read only through the Forgejo API:")
        self.assertIn("- Health: /api/healthz HTTP 200 status pass (cache:ping pass, "
                      "database:ping pass).", text)
        self.assertIn("- Version: 17.0.2; latest Forgejo release 17.0.2, up to date.", text)
        self.assertIn("Repositories visible to the token: 5, 417.9 MiB in total; largest "
                      "kypris/kypris-workspace 326.8 MiB", text)
        self.assertIn("last commit 2026-12-01T09:04:16Z, 2.8 hours ago; the city's JSONL export "
                      "last pushed 2026-12-01T09:04:21Z with 0 failed pushes in a row.", text)
        self.assertIn("Push mirrors of kypris/openclaw-config: not readable with this token "
                      "(HTTP 403); runners: not readable with this token (HTTP 403).", text)
        self.assertIn("- Findings: none.", text)
        self.assertIn("no SSH (ADR-0005 decision 4)", out[-1])
        self.assertIn("7 GET requests", out[-1])

    def test_report_reads_the_survey_record(self):
        data, _ = collect(version="17.0.1")
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(report.paphos_lines(d), ["paphos: not surveyed this pass."])
            (Path(d) / "survey").mkdir()
            (Path(d) / "survey" / "paphos.json").write_text(json.dumps(
                dict(data, findings=[{"text": paphos.VERSION_BEHIND, "issue": 41}])))
            out = report.paphos_lines(d)
        self.assertTrue(out[0].startswith("paphos (Forgejo 17.0.1)"))
        self.assertIn(paphos.VERSION_BEHIND + " (https://paphos.hound-celsius.ts.net/"
                      "kypris/openclaw-config/issues/41)", "\n".join(out))


if __name__ == "__main__":
    unittest.main()
