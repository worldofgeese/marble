#!/usr/bin/env python3
"""Stub-only tests for the backup gate (ticket home-manager-832c.8.3).

No Zerobyte, no key, no container, no pass: the job list is built in memory and
deploy.py's git is replaced, so the gate's own reading of the two trees and of
the receipts is what these tests pin. Three outcomes are proven end to end in a
scratch worktree: a fresh receipt allows the deploy, a stale or missing receipt
refuses it with the job, its volume, its time and the time to beat, and a
Zerobyte that cannot be read is infrastructure, not a missing backup.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
REPO = CITY.parents[1]
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: other tests load deploy.py into the same interpreter.
spec = importlib.util.spec_from_file_location("deploy_backup_gate", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
deploy.WORKTREE = str(REPO)
backup_gate = deploy.backup_gate

SINCE = 1764_200_000  # 2025-11-26 23:33 UTC, a stand-in for main's last bundle commit
JOB = "Database Logical Backups - Daily"
VOLUME = "Database Logical Backups"


def job(when, status="success", cron="12 3 * * *", name=JOB, volume=VOLUME):
    # lastBackupAt is milliseconds in the live API (read on 2026-11-30:
    # 1796020486269 comes back with thirteen digits), so the fixture speaks that unit.
    return {"name": name, "shortId": "job-db", "lastBackupStatus": status,
            "lastBackupAt": when * 1000, "lastBackupError": None,
            "nextBackupAt": (when + 86400) * 1000, "cronExpression": cron,
            "volume": {"name": volume, "shortId": "vol-db"}, "enabled": True}


def row(**overrides):
    base = {"what": "miniflux applies its embedded database migrations on start",
            "evidence": [{"kind": "unit-text", "anchor": "RUN_MIGRATIONS=1"}],
            "backups": [{"job": JOB, "volume": VOLUME}]}
    base.update(overrides)
    return {"miniflux.service": base}


def unit_text():
    return deploy._unit_texts(CITY.parents[1], CITY.parents[1] / "systemd" / "user")["miniflux.service"]


def evaluate(jobs, *, determination=None, text=None, previous="", since=SINCE):
    return backup_gate.evaluate(
        affected=["miniflux.service"], determination=determination or row(),
        changed={"miniflux.service": "its section in openclaw.quadlets changes"},
        since={"miniflux.service": {"at": since, "why": "the last change to its definition on main"}},
        text={"miniflux.service": unit_text()} if text is None else text,
        previous={"miniflux.service": previous},
        jobs=backup_gate.index(jobs), worktree=REPO)


class DeterminationTest(unittest.TestCase):
    """The asset file must describe the tree it ships with, not a memory of it."""

    def setUp(self):
        self.rows = backup_gate.load()
        self.texts = deploy._unit_texts(REPO, REPO / "systemd" / "user")

    def test_every_row_names_a_unit_the_bundle_still_defines(self):
        for unit in self.rows:
            self.assertIn(unit, self.texts, f"{unit} is not a unit in this checkout")

    def test_every_rows_evidence_still_holds(self):
        for unit, row in self.rows.items():
            with self.subTest(unit=unit):
                lines, problems, summary = backup_gate.evidence(
                    unit, row, self.texts.get(unit, ""), "", REPO)
                self.assertEqual(problems, [])
                self.assertEqual(len(lines), len(row["evidence"]))
                self.assertEqual(len(summary), len(row["evidence"]))

    def test_every_row_names_a_job_and_a_volume_or_nothing(self):
        for unit, row in self.rows.items():
            with self.subTest(unit=unit):
                self.assertTrue(row["what"].strip())
                for spec in row["backups"]:
                    self.assertTrue(spec["job"].strip())
                    self.assertTrue(spec["volume"].strip())

    def test_rows_with_a_machine_checked_evidence_cover_the_bundle_units(self):
        checked = {unit for unit, row in self.rows.items()
                   if any(item["kind"] in ("unit-text", "repo-note") for item in row["evidence"])}
        self.assertIn("miniflux.service", checked)
        self.assertIn("openclaw-gateway.service", checked)

    def test_vaultwarden_is_named_with_no_backup(self):
        self.assertEqual(self.rows["vaultwarden.service"]["backups"], [])


class ParserTest(unittest.TestCase):
    def test_sections_agrees_with_deploy_reading_the_bundle(self):
        bundle = (REPO / "openclaw.quadlets").read_text()
        mine = backup_gate.sections(bundle)
        theirs = deploy._unit_texts(REPO, REPO / "systemd" / "user")
        self.assertGreater(len(mine), 10)
        for unit in mine:
            self.assertIn(unit, theirs, f"{unit}: the two parsers disagree")

    def test_sections_keeps_the_quadlet_suffix_map_in_step(self):
        self.assertEqual(backup_gate.QUADLET_UNITS, deploy.QUADLET_UNITS)

    def test_a_section_is_only_the_part_with_its_name_and_kind(self):
        text = ("# FileName=a\n[Container]\nImage=x\n---\n"
                "# FileName=b\n[Container]\nImage=y\n---\n"
                "# FileName=c\n")
        self.assertEqual(sorted(backup_gate.sections(text)), ["a.service", "b.service"])

    def test_a_changed_section_puts_only_its_unit_on_the_list(self):
        bundle = (REPO / "openclaw.quadlets").read_text()
        before = backup_gate.sections(bundle)
        after = backup_gate.sections(bundle.replace("RUN_MIGRATIONS=1", "RUN_MIGRATIONS=0"))
        reasons = backup_gate.changed(before, after, ["openclaw.quadlets"], deploy._unit_of_path)
        self.assertEqual(sorted(reasons), ["miniflux.service"])

    def test_an_untouched_section_is_not_on_the_list(self):
        bundle = (REPO / "openclaw.quadlets").read_text()
        before = backup_gate.sections(bundle)
        after = dict(before)
        after["cloudflared.service"] = after["cloudflared.service"].replace(
            "AutoUpdate=registry", "AutoUpdate=local")
        reasons = backup_gate.changed(before, after, ["openclaw.quadlets"], deploy._unit_of_path)
        self.assertEqual(sorted(reasons), ["cloudflared.service"])

    def test_a_changed_systemd_unit_names_itself(self):
        reasons = backup_gate.changed({}, {}, ["systemd/user/openclaw-foo.service"], deploy._unit_of_path)
        self.assertEqual(reasons, {"openclaw-foo.service": "its systemd unit file changes"})


class LoadTest(unittest.TestCase):
    def write(self, data):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        with handle as out:
            json.dump(data, out)
        return handle.name

    def test_a_bad_version_is_a_loud_bug(self):
        with self.assertRaises(ValueError):
            backup_gate.load(self.write({"version": 2, "units": {}}))

    def test_a_bad_unit_name_is_a_loud_bug(self):
        with self.assertRaises(ValueError):
            backup_gate.load(self.write({"version": 1, "units": {"miniflux": row()["miniflux.service"]}}))

    def test_an_unknown_evidence_kind_is_a_loud_bug(self):
        data = {"version": 1, "units": {"miniflux.service": dict(
            row()["miniflux.service"], evidence=[{"kind": "vibes", "anchor": "x"}])}}
        with self.assertRaises(ValueError):
            backup_gate.load(self.write(data))

    def test_a_backup_needs_a_job_and_a_volume(self):
        data = {"version": 1, "units": {"miniflux.service": dict(
            row()["miniflux.service"], backups=[{"job": JOB}])}}
        with self.assertRaises(ValueError):
            backup_gate.load(self.write(data))

    def test_the_real_file_loads(self):
        self.assertIn("miniflux.service", backup_gate.load())


class JobsTest(unittest.TestCase):
    def test_a_missing_key_is_unavailable_not_a_missing_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(backup_gate.Unavailable):
                backup_gate.jobs(key_path=Path(tmp) / "nope")

    def test_an_api_that_does_not_answer_is_unavailable(self):
        def call(*args, **kwargs):
            raise OSError("connection refused")
        with tempfile.NamedTemporaryFile("w") as key:
            key.write("k")
            key.flush()
            with self.assertRaises(backup_gate.Unavailable) as caught:
                backup_gate.jobs(call_fn=call, key_path=key.name)
        self.assertIn("connection refused", str(caught.exception))

    def test_an_answer_that_is_not_a_list_is_unavailable(self):
        with tempfile.NamedTemporaryFile("w") as key:
            key.write("k")
            key.flush()
            with self.assertRaises(backup_gate.Unavailable):
                backup_gate.jobs(call_fn=lambda *a, **k: {"jobs": []}, key_path=key.name)

    def test_two_jobs_with_one_name_cannot_be_evidence(self):
        with self.assertRaises(backup_gate.Unavailable):
            backup_gate.index([job(1), job(2)])

    def test_the_job_list_is_indexed_by_name(self):
        self.assertIn(JOB, backup_gate.index([job(SINCE)]))

    def test_the_api_reports_milliseconds_and_the_gate_reads_seconds(self):
        self.assertEqual(backup_gate.seconds(1796020486269), 1796020486)
        self.assertEqual(backup_gate.seconds(1796020486), 1796020486)
        self.assertEqual(backup_gate.utc(backup_gate.seconds(1796020486269)), "2026-11-30 06:34 UTC")


class EvaluateTest(unittest.TestCase):
    def test_a_fresh_receipt_allows_the_deploy_and_names_it(self):
        report = evaluate([job(SINCE + 3600)])
        self.assertEqual(report["state"], "allowed")
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], ["miniflux.service"])
        self.assertEqual(report["units"][0]["backups"][0]["fresh"], True)
        message = report["message"]
        self.assertIn(JOB, message)
        self.assertIn(VOLUME, message)
        self.assertIn("2025-11-27 00:33 UTC", message)  # the receipt
        self.assertIn("2025-11-26 23:33 UTC", message)  # the time it beats
        self.assertIn("RUN_MIGRATIONS=1", message)

    def test_a_stale_receipt_refuses_with_the_job_the_times_and_the_cron(self):
        report = evaluate([job(SINCE - 3600)])
        self.assertEqual(report["state"], "refused")
        self.assertEqual(report["reason"], "backup_gate_refused")
        self.assertFalse(report["ok"])
        message = report["message"]
        self.assertIn("nothing was pushed", message)
        self.assertIn(JOB, message)
        self.assertIn(VOLUME, message)
        self.assertIn("2025-11-26 22:33 UTC", message)
        self.assertIn('its schedule is "12 3 * * *"', message)
        self.assertIn("re-plan this change with bd", message)

    def test_a_job_that_never_ran_refuses(self):
        report = evaluate([job(0, status="idle")])
        self.assertEqual(report["state"], "refused")
        self.assertIn("no completed backup at all", report["message"])

    def test_a_failed_last_run_refuses(self):
        report = evaluate([job(SINCE + 3600, status="failed")])
        self.assertEqual(report["state"], "refused")

    def test_a_job_the_data_file_names_but_zerobyte_lacks_refuses(self):
        report = evaluate([job(SINCE + 3600, name="Something Else - Daily")])
        self.assertEqual(report["state"], "refused")
        self.assertIn("does not exist", report["message"])

    def test_a_job_that_copies_another_volume_refuses(self):
        report = evaluate([job(SINCE + 3600, volume="OpenClaw Data")])
        self.assertEqual(report["state"], "refused")
        self.assertIn('copies the volume "OpenClaw Data"', report["message"])
        self.assertIn(VOLUME, report["message"])

    def test_a_unit_with_no_job_refuses_and_says_so(self):
        report = evaluate([job(SINCE + 3600)],
                          determination=row(backups=[]))
        self.assertEqual(report["state"], "refused")
        self.assertIn("no Zerobyte job", report["message"])
        self.assertIn("provision a job", report["message"])

    def test_an_anchor_that_no_longer_holds_refuses_and_names_the_asset(self):
        report = evaluate([job(SINCE + 3600)],
                          text={"miniflux.service": "Environment=OTHER=1"})
        self.assertEqual(report["state"], "refused")
        self.assertIn("assets/migrating-units.json", report["message"])

    def test_an_anchor_may_hold_on_either_side_of_the_change(self):
        report = evaluate([job(SINCE + 3600)],
                          text={"miniflux.service": "Environment=OTHER=1"},
                          previous="Environment=RUN_MIGRATIONS=1")
        self.assertEqual(report["state"], "allowed")

    def test_an_upstream_row_is_reported_as_documentation_only(self):
        determination = row(evidence=[{"kind": "upstream", "source": "https://example.test/docs",
                                       "note": "the server migrates on start"}])
        report = evaluate([job(SINCE + 3600)], determination=determination)
        self.assertEqual(report["state"], "allowed")
        self.assertIn("upstream documentation https://example.test/docs", report["message"])

    def test_the_report_is_json_safe(self):
        report = evaluate([job(SINCE + 3600)])
        self.assertEqual(json.loads(json.dumps(report)), report)


class DeployWiringTest(unittest.TestCase):
    """deploy.py reads the two trees, main's times and Zerobyte, and writes the
    verdict. Only git, the job list and the host are replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.worktree = Path(self.tmp.name) / "worktree"
        self.worktree.mkdir()
        self.before = (REPO / "openclaw.quadlets").read_text()
        self.after = self.before.replace("RUN_MIGRATIONS=1", "RUN_MIGRATIONS=0")
        (self.worktree / "openclaw.quadlets").write_text(self.after)
        (self.worktree / "AGENTS.md").write_text((REPO / "AGENTS.md").read_text())
        self.patches = [mock.patch.object(deploy, "WORKTREE", str(self.worktree)),
                        mock.patch.object(deploy, "git", side_effect=self.git)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def git(self, *args, check=True):
        if args[0] == "show":
            self.assertEqual(args[1], "origin/main:openclaw.quadlets")
            return self.before
        if args[0] == "log":
            return str(SINCE)
        raise AssertionError(f"unexpected git {args}")

    def test_no_migrating_unit_on_the_restart_list_reads_nothing(self):
        with mock.patch.object(backup_gate, "jobs") as jobs:
            self.assertIsNone(deploy.gate_backups(["openclaw.quadlets"], ["radicale.service"]))
        jobs.assert_not_called()

    def test_a_rewritten_migrating_unit_reads_zerobyte_and_allows_a_fresh_receipt(self):
        with mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "allowed")
        self.assertEqual(report["units"][0]["unit"], "miniflux.service")
        self.assertEqual(report["units"][0]["since"]["at"], SINCE)

    def test_a_broken_zerobyte_is_unavailable_not_a_missing_backup(self):
        with mock.patch.object(backup_gate, "jobs", side_effect=backup_gate.Unavailable("no key")):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "unavailable")
        self.assertEqual(report["reason"], "backup_gate_unavailable")
        self.assertIn("infrastructure", report["message"])

    def test_a_changed_systemd_unit_also_reaches_the_gate(self):
        other = dict(backup_gate.load())
        other["openclaw-foo.service"] = {"what": "foo migrates on start",
                                         "evidence": [{"kind": "unit-text", "anchor": "MIGRATE=1"}],
                                         "backups": [{"job": JOB, "volume": VOLUME}]}
        (self.worktree / "systemd" / "user").mkdir(parents=True)
        (self.worktree / "systemd" / "user" / "openclaw-foo.service").write_text("ExecStart=/x\n")
        with mock.patch.object(backup_gate, "load", return_value=other), \
             mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["systemd/user/openclaw-foo.service"], ["openclaw-foo.service"])
        self.assertIsNotNone(report)
        self.assertEqual(report["state"], "refused")
        self.assertIn("MIGRATE=1", report["message"])

    def test_a_refusal_emits_a_hard_failure_with_its_own_reason(self):
        change = {"change_id": "c1", "class": "app", "title": "miniflux", "issue": ""}
        calls = []

        def fake_done(*args, **kwargs):
            calls.append(args)
            raise SystemExit(0)

        with mock.patch.object(deploy, "done", side_effect=fake_done), \
             mock.patch.object(deploy, "RECEIPT", ("bead-1", {"attempt_id": "a1"})), \
             mock.patch.object(deploy.wt, "read_receipt",
                               return_value={"attempt_id": "a1", "cleanup": "done"}):
            with self.assertRaises(SystemExit):
                deploy.result("fail", "failed", change, "refused", backup_gate="backup-gate.json",
                              gc={"gc.failure_class": "hard",
                                  "gc.failure_reason": "backup_gate_refused"})
        outcome, summary, metadata = calls[0]
        self.assertEqual(outcome, "fail")
        self.assertEqual(metadata["gc.failure_class"], "hard")
        self.assertEqual(metadata["gc.failure_reason"], "backup_gate_refused")
        self.assertEqual(metadata["marble.backup_gate"], "backup-gate.json")
        self.assertEqual(metadata["marble.result"], "failed")
        self.assertEqual(metadata["marble.worktree_cleanup"], "done")


if __name__ == "__main__":
    unittest.main()
