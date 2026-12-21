#!/usr/bin/env python3
"""Stub-only tests for the backup gate (ticket home-manager-832c.8.3).

No Zerobyte, no key, no container, no pass: the job list is built in memory and
deploy.py's git is replaced, so the gate's own reading of the two trees and of
the receipts is what these tests pin. Three outcomes are proven end to end in a
scratch worktree: a fresh receipt allows the deploy, a stale or missing receipt
refuses it with the job, its volume, its time and the time to beat, and a
Zerobyte that cannot be read is infrastructure, not a missing backup.
"""
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
# A copy of the state repo (fixtures/state/README.md). The real tree is checked
# in marble/city/state_checks/test_backup_gate.py.
REPO = Path(__file__).resolve().parent / "fixtures" / "state"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: other tests load deploy.py into the same interpreter.
spec = importlib.util.spec_from_file_location("deploy_backup_gate", STEPS / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
deploy.WORKTREE = str(REPO)
backup_gate = deploy.backup_gate
# `check` reads the bundle from backup_gate.REPO: the fixture copy, not the host's clone.
backup_gate.REPO = REPO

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


# The first real restore-test receipt (db-restore-test, loving-kypris,
# 2026-12-01 09:06 UTC, format 2, every dump ok), copied byte for byte.
RECEIPT = json.loads((Path(__file__).resolve().parent / "fixtures" / "restore-proof.json").read_text())
RECEIPT_AT = 1796115964  # its "created", 2026-12-01T09:06:04+00:00


def fresh_receipt(**overrides):
    """The real receipt, re-dated to an hour ago (or as overridden)."""
    from datetime import datetime, timezone
    receipt = dict(RECEIPT, **overrides)
    if "created" not in overrides:
        receipt["created"] = datetime.fromtimestamp(
            datetime.now(timezone.utc).timestamp() - 3600, timezone.utc).isoformat()
    return receipt


def systemctl(starts, receipt=None):
    """A fake `ssh host` answering `systemctl --user show` with these starts and
    the restore-test read with this receipt (default: a fresh real one; the
    string "missing" for none; an int for that exit code)."""
    def host(script, timeout=None):
        if script == backup_gate.RESTORE_SCRIPT:
            got = fresh_receipt() if receipt is None else receipt
            if got == "missing":
                return subprocess.CompletedProcess(["ssh"], backup_gate.NO_RECEIPT, b"", b"")
            if isinstance(got, int):
                return subprocess.CompletedProcess(["ssh"], got, b"", b"boom")
            return subprocess.CompletedProcess(["ssh"], 0, json.dumps(got).encode(), b"")
        units = script.split("--timestamp=unix", 1)[1].split()
        out = "".join(f"Id={unit}\nActiveEnterTimestamp="
                      f"{'' if starts.get(unit) is None else '@' + str(starts[unit])}\n\n"
                      for unit in units)
        return subprocess.CompletedProcess(["ssh"], 0, out.encode(), b"")
    return host


class FakeGit:
    """main's history as git prints it (bead home-manager-832c.8.12).

    commits: newest first, each (commit time, bundle before or None for an
    added file, bundle after). paths: newest commit time of the other paths a
    unit is dated by (its systemd file, the stack files it reads). `log -1` over
    paths answers as git does: the newest commit touching any of them, the
    bundle included, which is what the whole-file gate read."""

    def __init__(self, commits, paths=None, show=None):
        self.commits, self.paths, self.show = commits, paths or {}, show
        self.blobs = {}
        self.calls = []

    def blob(self, text):
        if text is None:
            return "0" * 40
        sha = hashlib.sha1(text.encode()).hexdigest()
        self.blobs[sha] = text
        return sha

    def __call__(self, *args, check=True):
        self.calls.append(args)
        if args[0] == "fetch":
            return ""
        if args[0] == "show":
            return self.show
        if args[0] == "cat-file":
            return self.blobs[args[2]]
        if args[0] == "log" and "--raw" in args:
            out = []
            for n, (at, before, after) in enumerate(self.commits):
                out += [f"commit {n:040x} {at}", "",
                        f":100644 100644 {self.blob(before)} {self.blob(after)} M\topenclaw.quadlets", ""]
            return "\n".join(out)
        if args[0] == "log":
            asked = args[args.index("--") + 1:]
            times = [t for path, t in self.paths.items() if path in asked]
            if "openclaw.quadlets" in asked and self.commits:
                times.append(self.commits[0][0])
            return str(max(times)) if times else ""
        raise AssertionError(f"unexpected git {args}")


def added(when, bundle=None, **kwargs):
    """A history whose one commit adds the bundle at `when`: every section's time."""
    return FakeGit([(when, None, bundle if bundle is not None else
                     (REPO / "openclaw.quadlets").read_text())], **kwargs)


def bundle_with(**sections_text):
    """A small bundle: one [Container] section per unit, in this order."""
    return "\n---\n".join(f"# FileName={name}\n[Container]\n{body}\n"
                           for name, body in sections_text.items())


def unit_text():
    return deploy._unit_texts(REPO, REPO / "systemd" / "user")["miniflux.service"]


def evaluate(jobs, *, determination=None, text=None, previous="", since=SINCE, restore=None):
    return backup_gate.evaluate(
        restore=backup_gate.summarize(fresh_receipt()) if restore is None else restore,
        affected=["miniflux.service"], determination=determination or row(),
        changed={"miniflux.service": "its section in openclaw.quadlets changes"},
        since={"miniflux.service": {"at": since, "why": "the last change to its definition on main"}},
        text={"miniflux.service": unit_text()} if text is None else text,
        previous={"miniflux.service": previous},
        jobs=backup_gate.index(jobs), worktree=REPO)


class DeterminationTest(unittest.TestCase):
    """The asset file must describe the tree it ships with, not a memory of it.
    Here the tree is the fixture copy; state_checks/test_backup_gate.py checks the real one."""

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

    def test_vaultwarden_is_covered_by_its_dump_and_its_volume(self):
        # Bead vo39 / 832c.11.28.2.1.1: the SQLite database through the logical
        # dump (online backup API), the RSA key and attachments through the
        # volume job; each with its pre-update copy as the alternative.
        self.assertEqual({spec["volume"] for spec in self.rows["vaultwarden.service"]["backups"]},
                         {"Database Logical Backups", "Vaultwarden Data"})

    def test_every_unit_names_a_backup(self):
        self.assertEqual([unit for unit, row in self.rows.items() if not row["backups"]], [])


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
        (self.worktree / "docs" / "runbooks").mkdir(parents=True, exist_ok=True)
        (self.worktree / "docs" / "runbooks" / "joshu.md").write_text(
            (REPO / "docs" / "runbooks" / "joshu.md").read_text()
        )
        self.starts = {}
        self.history = added(SINCE, self.before)
        self.patches = [mock.patch.object(deploy, "WORKTREE", str(self.worktree)),
                        mock.patch.object(deploy, "git", side_effect=self.git),
                        mock.patch.object(deploy, "host", side_effect=self.host)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def host(self, script, timeout=None):
        return systemctl(self.starts, getattr(self, "receipt", None))(script, timeout)

    def git(self, *args, check=True):
        if args[0] == "show":
            self.assertEqual(args[1], "origin/main:openclaw.quadlets")
            return self.before
        return self.history(*args, check=check)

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

    def test_a_restart_after_the_commit_moves_the_baseline(self):
        # podman auto-update recreated miniflux an hour after main's commit: a
        # receipt from between the two copied the data before that migration.
        self.starts["miniflux.service"] = SINCE + 3600
        with mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "refused")
        self.assertEqual(report["units"][0]["since"]["at"], SINCE + 3600)
        self.assertIn("last started", report["units"][0]["since"]["why"])
        with mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 3660)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "allowed")

    def test_a_host_that_cannot_answer_is_unavailable(self):
        def broken(script, timeout=None):
            return subprocess.CompletedProcess(["ssh"], 255, b"", b"no route")
        with mock.patch.object(deploy, "host", side_effect=broken), \
             mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "unavailable")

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


class BaselineTest(unittest.TestCase):
    def setUp(self):
        # a, b and c are systemd units, never in the bundle: their files date them.
        self.git = FakeGit([(SINCE - 900, None, "")],
                           {f"systemd/user/{u}": SINCE for u in ("a.service", "b.service", "c.service")})

    def test_the_later_of_commit_and_start_wins(self):
        since = backup_gate.baseline(["a.service", "b.service", "c.service"], self.git,
                                     systemctl({"a.service": SINCE + 5, "b.service": SINCE - 5,
                                                "c.service": None}))
        self.assertEqual([since[u]["at"] for u in ("a.service", "b.service", "c.service")],
                         [SINCE + 5, SINCE, SINCE])

    def test_an_unreadable_start_is_unavailable(self):
        def odd(script, timeout=None):
            return subprocess.CompletedProcess(["ssh"], 0,
                                               b"Id=a.service\nActiveEnterTimestamp=Tue 00:11\n", b"")
        with self.assertRaises(backup_gate.Unavailable):
            backup_gate.started(["a.service"], odd)

    def test_a_unit_systemd_does_not_report_is_unavailable(self):
        def short(script, timeout=None):
            return subprocess.CompletedProcess(["ssh"], 0, b"Id=a.service\nActiveEnterTimestamp=\n", b"")
        with self.assertRaises(backup_gate.Unavailable):
            backup_gate.started(["a.service", "b.service"], short)

    def test_a_bad_unit_name_never_reaches_the_shell(self):
        with self.assertRaises(backup_gate.Unavailable):
            backup_gate.started(["a.service; rm -rf /"], systemctl({}))


class AlternativeJobsTest(unittest.TestCase):
    PRE = "Database Logical Backups - Pre-update"

    def determination(self):
        return row(backups=[{"job": JOB, "volume": VOLUME}, {"job": self.PRE, "volume": VOLUME}])

    def test_one_fresh_job_covers_its_volume(self):
        report = evaluate([job(SINCE - 60), job(SINCE + 60, name=self.PRE, cron="0 0 * * *")],
                          determination=self.determination())
        self.assertEqual(report["state"], "allowed", report["message"])

    def test_no_fresh_job_refuses_and_names_both(self):
        report = evaluate([job(SINCE - 60), job(SINCE - 30, name=self.PRE, cron="0 0 * * *")],
                          determination=self.determination())
        self.assertEqual(report["state"], "refused")
        self.assertIn(JOB, report["message"])
        self.assertIn(self.PRE, report["message"])

    def test_every_volume_still_needs_its_own_receipt(self):
        rows = row(backups=[{"job": JOB, "volume": VOLUME},
                            {"job": "Readeck Data - Daily", "volume": "Readeck Data"}])
        report = evaluate([job(SINCE + 60),
                           job(SINCE - 60, name="Readeck Data - Daily", volume="Readeck Data")],
                          determination=rows)
        self.assertEqual(report["state"], "refused")
        self.assertIn("Readeck Data - Daily", report["message"])

    def test_a_job_on_the_wrong_volume_refuses_even_beside_a_fresh_one(self):
        report = evaluate([job(SINCE + 60), job(SINCE + 60, name=self.PRE, volume="Elsewhere")],
                          determination=self.determination())
        self.assertEqual(report["state"], "refused")
        self.assertIn("Elsewhere", report["message"])


class CheckCommandTest(unittest.TestCase):
    def test_the_repo_is_the_checkout_or_else_the_state_clone(self):
        # In the repo the bundle is three levels up; the city copy at
        # /srv/marble/city/assets/ has none there and reads the state clone.
        # The real checkout is checked in marble/city/state_checks/test_backup_gate.py.
        with tempfile.TemporaryDirectory() as root:
            here = Path(root) / "srv" / "marble" / "city" / "assets" / "backup_gate.py"
            self.assertEqual(backup_gate.repo_root(here, clone=Path("/clone"), env={}), Path("/clone"))
            (Path(root) / "srv" / backup_gate.BUNDLE).parent.mkdir(parents=True)
            (Path(root) / "srv" / backup_gate.BUNDLE).write_text("")
            self.assertEqual(backup_gate.repo_root(here, clone=Path("/clone"), env={}), Path(root) / "srv")

    def test_marble_state_checkout_names_the_state_checkout(self):
        # After ADR-0015 step 6 Marble's checkout holds no bundle; the setting
        # names the state checkout, and one without the bundle is an error.
        with tempfile.TemporaryDirectory() as root:
            here = Path(root) / "marble" / "marble" / "city" / "assets" / "backup_gate.py"
            state = Path(root) / "openclaw-config"
            state.mkdir()
            env = {backup_gate.STATE_CHECKOUT: str(state)}
            with self.assertRaises(ValueError):
                backup_gate.repo_root(here, clone=Path("/clone"), env=env)
            (state / backup_gate.BUNDLE).write_text("")
            self.assertEqual(backup_gate.repo_root(here, clone=Path("/clone"), env=env), state)
            self.assertEqual(backup_gate.repo_root(here, clone=Path("/clone"), env={}), Path("/clone"))

    def test_check_covers_every_migrating_unit(self):
        rows = backup_gate.load()
        live = {}
        for unit_row in rows.values():
            for spec in unit_row["backups"]:
                live[spec["job"]] = job(SINCE + 60, name=spec["job"], volume=spec["volume"])
        report = backup_gate.check(rows, jobs_fn=lambda: backup_gate.index(list(live.values())),
                                   git_fn=added(SINCE), host_fn=systemctl({}))
        self.assertEqual(report["state"], "allowed", report.get("message"))
        self.assertEqual(report["checked"], sorted(rows))

    def test_check_refuses_a_receipt_older_than_the_last_start(self):
        rows = backup_gate.load()
        live = [job(SINCE + 60, name=spec["job"], volume=spec["volume"])
                for unit_row in rows.values() for spec in unit_row["backups"]]
        live = list({item["name"]: item for item in live}.values())
        report = backup_gate.check(rows, jobs_fn=lambda: backup_gate.index(live),
                                   git_fn=added(SINCE),
                                   host_fn=systemctl({"vaultwarden.service": SINCE + 120}))
        self.assertEqual(report["state"], "refused")
        refused = [u["unit"] for u in report["units"] if not u["ok"]]
        self.assertEqual(refused, ["vaultwarden.service"])

    def test_the_command_exit_code_follows_the_state(self):
        for state, code in (("allowed", 0), ("refused", 1), ("unavailable", 3)):
            with mock.patch.object(backup_gate, "check", return_value={"state": state}), \
                 mock.patch("sys.stdout"):
                self.assertEqual(backup_gate.main(["check"]), code)
        with mock.patch("sys.stderr"):
            self.assertEqual(backup_gate.main([]), 2)


class SectionScopedDefinitionTest(unittest.TestCase):
    """Bead home-manager-832c.8.12: a unit's definition time is its own section,
    its systemd files and the stack files it reads, never another app's section;
    and a git that cannot answer fails the gate closed."""

    OLD = bundle_with(**{"miniflux": "Environment=RUN_MIGRATIONS=1", "radicale": "Image=r:1"})
    OTHER = bundle_with(**{"miniflux": "Environment=RUN_MIGRATIONS=1", "radicale": "Image=r:2"})

    def history(self, **paths):
        # miniflux's section last changed at SINCE; an 08:38-style commit to
        # radicale alone came ten minutes later.
        first = bundle_with(**{"miniflux": "Environment=RUN_MIGRATIONS=0", "radicale": "Image=r:1"})
        return FakeGit([(SINCE + 600, self.OLD, self.OTHER), (SINCE, first, self.OLD),
                        (SINCE - 900, None, first)], paths)

    def test_another_units_section_commit_does_not_move_the_baseline(self):
        since = backup_gate.baseline(["miniflux.service"], self.history(), systemctl({}))
        self.assertEqual(since["miniflux.service"]["at"], SINCE)
        self.assertEqual(backup_gate.baseline(["radicale.service"], self.history(),
                                              systemctl({}))["radicale.service"]["at"], SINCE + 600)

    def test_a_receipt_from_before_another_apps_commit_still_allows_the_deploy(self):
        # H1: the receipt (SINCE + 60) predates the bundle's last commit, which
        # touched radicale only, so miniflux's backup is still fresh.
        since = backup_gate.baseline(["miniflux.service"], self.history(), systemctl({}))
        report = backup_gate.evaluate(
            affected=["miniflux.service"], determination=row(),
            changed={"miniflux.service": "its section in openclaw.quadlets changes"}, since=since,
            text={"miniflux.service": unit_text()}, previous={"miniflux.service": ""},
            jobs=backup_gate.index([job(SINCE + 60)]), worktree=REPO,
            restore=backup_gate.summarize(fresh_receipt()))
        self.assertEqual(report["state"], "allowed", report["message"])

    def test_a_file_the_unit_reads_moves_the_baseline(self):
        git = self.history(**{"miniflux/extra.env": SINCE + 900})
        since = backup_gate.baseline(["miniflux.service"], git, systemctl({}),
                                     reads={"miniflux.service": ["miniflux/extra.env"]})
        self.assertEqual(since["miniflux.service"]["at"], SINCE + 900)
        self.assertIn("miniflux/extra.env", git.calls[-1])

    def test_its_systemd_drop_in_moves_the_baseline(self):
        git = self.history(**{"systemd/user/miniflux.service.d": SINCE + 300})
        since = backup_gate.baseline(["miniflux.service"], git, systemctl({}))
        self.assertEqual(since["miniflux.service"]["at"], SINCE + 300)

    def test_a_failed_git_fails_closed(self):
        def broken(*args, check=True):
            raise RuntimeError("fatal: bad revision 'origin/main'")
        with self.assertRaises(backup_gate.GitFailed):
            backup_gate.baseline(["miniflux.service"], broken, systemctl({}))

    def test_git_that_prints_no_history_fails_closed(self):
        with self.assertRaises(backup_gate.GitFailed):
            backup_gate.definition_time("miniflux.service", lambda *a, **k: "")

    def test_the_default_git_raises_on_a_nonzero_exit(self):
        # M2: _git returned "" on failure, which read as "never changed".
        failed = subprocess.CompletedProcess(["git"], 128, "", "fatal: not a git repository")
        with mock.patch.object(backup_gate.subprocess, "run", return_value=failed):
            with self.assertRaises(backup_gate.GitFailed):
                backup_gate.definition_time("miniflux.service")

    def test_check_reports_a_failed_git_and_exits_78(self):
        def broken(*args, check=True):
            raise RuntimeError("fatal: unable to read origin/main")
        report = backup_gate.check(row(), jobs_fn=lambda: backup_gate.index([job(SINCE + 60)]),
                                   git_fn=broken, host_fn=systemctl({}), reads={})
        self.assertEqual(report["state"], "unavailable")
        self.assertEqual(report["reason"], "backup_gate_git_failed")
        with mock.patch.object(backup_gate, "check", return_value=report), mock.patch("sys.stdout"):
            self.assertEqual(backup_gate.main(["check"]), 78)

    def test_check_asks_only_about_the_named_migrating_units(self):
        live = backup_gate.index([job(SINCE + 60)])
        self.assertIsNone(backup_gate.check(row(), jobs_fn=lambda: live, git_fn=self.history(),
                                            host_fn=systemctl({}), units=["radicale.service"],
                                            reads={}))
        report = backup_gate.check(row(), jobs_fn=lambda: live, git_fn=self.history(),
                                   host_fn=systemctl({}), units=["miniflux.service", "radicale.service"],
                                   reads={})
        self.assertEqual(report["checked"], ["miniflux.service"])


class DeployInPassTest(DeployWiringTest):
    """H2: inside one pass, change c1 pushes a bundle commit for another app;
    change c2's migrating unit keeps its own baseline."""

    def setUp(self):
        super().setUp()
        other = self.before.replace("# FileName=radicale", "# FileName=radicale\n# c1 was here", 1)
        self.assertNotEqual(other, self.before)
        self.after = other.replace("RUN_MIGRATIONS=1", "RUN_MIGRATIONS=0")
        (self.worktree / "openclaw.quadlets").write_text(self.after)
        self.history = FakeGit([(SINCE + 600, self.before, other), (SINCE, None, self.before)])
        self.before = other

    def test_c1s_push_does_not_refuse_c2(self):
        with mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "allowed", report["message"])
        self.assertEqual(report["units"][0]["since"]["at"], SINCE)

    def test_a_failed_git_in_the_deploy_fails_closed(self):
        def git(*args, check=True):
            if args[0] == "show":
                return self.before
            if check:
                raise RuntimeError("git log failed: fatal: bad object origin/main")
            return ""
        with mock.patch.object(deploy, "git", side_effect=git), \
             mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            report = deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])
        self.assertEqual(report["state"], "unavailable")
        self.assertEqual(report["reason"], "backup_gate_git_failed")


class RestoreReceiptTest(unittest.TestCase):
    """Bead home-manager-832c.8.8.2.1: a unit whose database is in the logical
    dumps needs the nightly restore-test receipt to be ok and at most 7 d old."""

    def test_the_real_receipt_proves_a_restore_and_reads_as_a_report_line(self):
        entry = backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 3 * 3600)
        self.assertIsNone(entry["problem"])
        self.assertEqual(entry["created"], RECEIPT_AT)
        self.assertEqual(entry["age"], 3 * 3600)
        self.assertEqual(len(entry["databases"]), 7)
        self.assertEqual(entry["failed"], [])
        self.assertEqual(backup_gate.restore_line(entry),
                         "Restore test: ok, 7 dumps restored on 2026-12-01 09:06 UTC "
                         "(3 h old; the limit is 7 d).")

    def test_a_receipt_older_than_seven_days_is_a_problem(self):
        self.assertIsNone(backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 7 * 86400)["problem"])
        entry = backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 8 * 86400)
        self.assertIn("8 d old, older than the 7 d limit", entry["problem"])
        self.assertIn("older than the 7 d limit", backup_gate.restore_line(entry))

    def test_a_failed_receipt_is_a_problem_with_its_error(self):
        failed = dict(RECEIPT, ok=False, error="miniflux: 3 tables, expected 14")
        entry = backup_gate.summarize(failed, now=RECEIPT_AT + 60)
        self.assertIn("failed (miniflux: 3 tables, expected 14)", entry["problem"])
        dbs = dict(RECEIPT["databases"], joshu=dict(RECEIPT["databases"]["joshu"], ok=False))
        entry = backup_gate.summarize(dict(RECEIPT, ok=False, databases=dbs), now=RECEIPT_AT + 60)
        self.assertIn("failed: joshu", entry["problem"])

    def test_an_unreadable_or_old_format_receipt_is_a_problem(self):
        for bad in ("unreadable", {"format": 1, "ok": True, "created": RECEIPT["created"]},
                    dict(RECEIPT, created="yesterday")):
            self.assertIn("not a readable format 2", backup_gate.summarize(bad)["problem"])

    def test_the_host_read_maps_missing_to_a_problem_and_a_dead_host_to_unavailable(self):
        self.assertIn("there is no restore-test receipt",
                      backup_gate.restore_receipt(systemctl({}, "missing"))["problem"])
        with self.assertRaises(backup_gate.Unavailable):
            backup_gate.restore_receipt(systemctl({}, 255))
        got = backup_gate.restore_receipt(systemctl({}, RECEIPT), now=RECEIPT_AT + 60)
        self.assertIsNone(got["problem"])
        self.assertIn("podman volume inspect openclaw_db_logical_backups --format '{{.Mountpoint}}'",
                      backup_gate.RESTORE_SCRIPT)
        self.assertIn('/restore-proof.json"', backup_gate.RESTORE_SCRIPT)

    def test_a_stale_receipt_refuses_a_dump_unit_with_a_fresh_zerobyte_copy(self):
        stale = backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 8 * 86400)
        report = evaluate([job(SINCE + 3600)], restore=stale)
        self.assertEqual(report["state"], "refused")
        self.assertIn("older than the 7 d limit", report["message"])
        self.assertEqual(report["units"][0]["restore"]["created"], RECEIPT_AT)
        fresh = backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 3600)
        report = evaluate([job(SINCE + 3600)], restore=fresh)
        self.assertEqual(report["state"], "allowed", report["message"])
        self.assertIn("the restore test of 2026-12-01 09:06 UTC restored every dump", report["message"])

    def test_a_failed_receipt_refuses_a_dump_unit(self):
        failed = backup_gate.summarize(dict(RECEIPT, ok=False, error="boom"), now=RECEIPT_AT + 60)
        self.assertEqual(evaluate([job(SINCE + 3600)], restore=failed)["state"], "refused")

    def test_a_dump_unit_with_no_receipt_read_refuses(self):
        report = backup_gate.evaluate(
            affected=["miniflux.service"], determination=row(),
            changed={"miniflux.service": "x"}, since={"miniflux.service": {"at": SINCE, "why": "x"}},
            text={"miniflux.service": unit_text()}, previous={"miniflux.service": ""},
            jobs=backup_gate.index([job(SINCE + 3600)]), worktree=REPO, restore=None)
        self.assertEqual(report["state"], "refused")
        self.assertIn("no restore-test receipt was read", report["message"])

    def test_a_unit_outside_the_dumps_ignores_the_receipt(self):
        determination = row(backups=[{"job": "OpenClaw Data - Daily", "volume": "OpenClaw Data"}])
        stale = backup_gate.summarize(RECEIPT, now=RECEIPT_AT + 30 * 86400)
        report = evaluate([job(SINCE + 3600, name="OpenClaw Data - Daily", volume="OpenClaw Data")],
                          determination=determination, restore=stale)
        self.assertEqual(report["state"], "allowed", report["message"])
        self.assertNotIn("restore", report["units"][0])

    def test_the_real_rows_that_carry_dumps(self):
        dump = sorted(u for u, r in backup_gate.load().items() if backup_gate.uses_dump(r))
        self.assertEqual(dump, ["joshu.service", "miniflux.service", "readeck.service",
                                "tracearr.service", "vaultwarden.service"])


class DeployRestoreTest(DeployWiringTest):
    """The deploy step's gate reads the receipt through its own host() and
    refuses a migrating database update on a stale or failed one."""

    def gate(self):
        with mock.patch.object(backup_gate, "jobs", return_value=backup_gate.index([job(SINCE + 60)])):
            return deploy.gate_backups(["openclaw.quadlets"], ["miniflux.service"])

    def test_a_stale_receipt_refuses_the_deploy(self):
        self.receipt = fresh_receipt(created="2026-11-20T04:22:00+00:00")
        report = self.gate()
        self.assertEqual(report["state"], "refused")
        self.assertEqual(report["reason"], "backup_gate_refused")
        self.assertIn("older than the 7 d limit", report["message"])

    def test_a_failed_receipt_refuses_the_deploy(self):
        self.receipt = fresh_receipt(ok=False, error="restore of miniflux failed")
        self.assertEqual(self.gate()["state"], "refused")

    def test_no_receipt_refuses_the_deploy(self):
        self.receipt = "missing"
        self.assertIn("there is no restore-test receipt", self.gate()["message"])

    def test_an_unreadable_host_is_unavailable(self):
        self.receipt = 255
        self.assertEqual(self.gate()["state"], "unavailable")

    def test_a_fresh_receipt_allows_the_deploy(self):
        self.assertEqual(self.gate()["state"], "allowed")


class CheckRestoreAndFetchTest(unittest.TestCase):
    """`backup_gate.py check`: the receipt (8.8.2.1) and a fetch before dating
    definitions (8.12.1)."""

    def live(self, rows):
        found = {spec["job"]: job(SINCE + 60, name=spec["job"], volume=spec["volume"])
                 for unit_row in rows.values() for spec in unit_row["backups"]}
        return lambda: backup_gate.index(list(found.values()))

    def test_a_stale_receipt_refuses_exactly_the_dump_units(self):
        rows = backup_gate.load()
        report = backup_gate.check(rows, jobs_fn=self.live(rows), git_fn=added(SINCE),
                                   host_fn=systemctl({}, fresh_receipt(created="2026-11-01T04:20:00+00:00")))
        self.assertEqual(report["state"], "refused")
        self.assertEqual(sorted(u["unit"] for u in report["units"] if not u["ok"]),
                         sorted(u for u, r in rows.items() if backup_gate.uses_dump(r)))

    def test_check_fetches_origin_before_it_reads_main(self):
        git = added(SINCE)
        report = backup_gate.check(row(), jobs_fn=self.live(row()), git_fn=git,
                                   host_fn=systemctl({}), reads={})
        self.assertEqual(git.calls[0], ("fetch", "-q", "origin"))
        self.assertEqual(report["origin_main"], {"fetched": True})
        self.assertEqual(report["state"], "allowed", report["message"])

    def test_a_failed_fetch_is_named_and_does_not_change_the_verdict(self):
        inner = added(SINCE)

        def git(*args, check=True):
            if args[0] == "fetch":
                raise RuntimeError("exit 128: Could not resolve host")
            return inner(*args, check=check)
        report = backup_gate.check(row(), jobs_fn=self.live(row()), git_fn=git,
                                   host_fn=systemctl({}), reads={})
        self.assertEqual(report["state"], "allowed")
        self.assertFalse(report["origin_main"]["fetched"])
        self.assertIn("origin/main was not refreshed (exit 128: Could not resolve host)",
                      report["message"])

    def test_the_default_fetch_is_bounded(self):
        with mock.patch.object(backup_gate.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("git", backup_gate.FETCH_TIMEOUT)) as run:
            self.assertFalse(backup_gate.fetch()["fetched"])
        self.assertEqual(run.call_args.kwargs["timeout"], backup_gate.FETCH_TIMEOUT)
        self.assertEqual(run.call_args.args[0][-3:], ["fetch", "-q", "origin"])


if __name__ == "__main__":
    unittest.main()
