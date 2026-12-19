#!/usr/bin/env python3
"""marble-migration's stages (#1114) and db_freshness (#1109).

The stages talk to the host only through migrate.host, migrate.host_json,
migrate.systemctl and migrate.volume_exists; these tests stub those, so they
run no podman, ssh or systemctl."""
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[3]
STEPS = ROOT / "marble/city/assets/steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


migrate = load("migrate", "marble/city/assets/steps/migrate.py")
dbf = load("db_freshness", "marble/city/assets/db_freshness.py")
sys.modules["migrate"] = migrate
push_step = load("migrate_push_step", "marble/city/assets/steps/migrate-push.py")
finish_step = load("migrate_finish_step", "marble/city/assets/steps/migrate-finish.py")
rehearse_step = load("migrate_rehearse_step", "marble/city/assets/steps/migrate-rehearse.py")
backup_step = load("migrate_backup_step", "marble/city/assets/steps/migrate-backup.py")

BEFORE = """# FileName=miniflux-db
[Container]
ContainerName=miniflux-db
Secret=miniflux_db_password,type=env,target=POSTGRES_PASSWORD
Environment=POSTGRES_USER=miniflux POSTGRES_DB=miniflux
HealthCmd=pg_isready -U miniflux -d miniflux
Image=docker.io/library/postgres:19
Volume=openclaw_miniflux_db_data_pg19:/var/lib/postgresql:Z
---
# FileName=miniflux
[Unit]
Requires=docktail.service miniflux-db.service
After=miniflux-db.service
[Container]
Image=ghcr.io/miniflux/miniflux:latest
---
# FileName=readeck
[Container]
Image=codeberg.org/readeck/readeck:latest
"""
AFTER = BEFORE.replace("postgres:19", "postgres:20").replace("_pg19:", "_pg20:")
DB = "miniflux-db.service"


class ShapeTest(unittest.TestCase):
    def test_a_new_major_on_a_new_volume_is_a_migration(self):
        info, problems = migrate.shape(BEFORE, AFTER, DB, ["openclaw.quadlets", "docs/runbooks/miniflux.md"])
        self.assertEqual(problems, [])
        self.assertEqual(info, {
            "database": DB, "container": "miniflux-db",
            "old_image": "docker.io/library/postgres:19", "image": "docker.io/library/postgres:20",
            "old_volume": "openclaw_miniflux_db_data_pg19", "volume": "openclaw_miniflux_db_data_pg20",
            "mount": "/var/lib/postgresql", "secret": "miniflux_db_password"})

    def refused(self, after, paths=("openclaw.quadlets",), want=""):
        info, problems = migrate.shape(BEFORE, after, DB, list(paths))
        self.assertIsNone(info)
        self.assertTrue(problems)
        if want:
            self.assertIn(want, "; ".join(problems))

    def test_another_unit_may_not_change(self):
        self.refused(AFTER.replace("readeck:latest", "readeck:0.20"), want="only miniflux-db.service")

    def test_only_the_image_and_the_volume_change(self):
        self.refused(AFTER.replace("pg_isready -U", "pg_isready -q -U"), want="beyond its Image=")

    def test_the_image_must_move_to_a_fixed_tag(self):
        self.refused(AFTER.replace("postgres:20", "postgres:latest"), want="floats")
        self.refused(BEFORE.replace("_pg19:", "_pg20:"), want="one Image=")

    def test_the_data_must_go_to_a_new_volume_at_the_same_mount(self):
        self.refused(BEFORE.replace("postgres:19", "postgres:20"), want="exactly one")
        self.refused(AFTER.replace("_pg20:/var/lib/postgresql:Z", "_pg20:/data:Z"), want="keep the mount")
        self.refused(AFTER.replace("openclaw_miniflux_db_data_pg20", "/srv/pg20"), want="named podman volume")
        self.refused(AFTER.replace("openclaw_miniflux_db_data_pg20", "pg20.volume"), want="not a .volume")
        self.refused(AFTER.replace("openclaw_miniflux_db_data_pg20", "pg20;rm"), want="letters, digits")

    def test_a_unit_the_copy_server_cannot_mirror_is_moved_by_hand(self):
        for line in ("User=999", "Exec=postgres -c shared_buffers=1GB",
                     "Environment=PGDATA=/var/lib/postgresql/data/pgdata"):
            body = lambda t: t.replace("HealthCmd=", f"{line}\nHealthCmd=", 1)  # noqa: E731
            info, problems = migrate.shape(body(BEFORE), body(AFTER), DB, ["openclaw.quadlets"])
            self.assertIsNone(info, line)
            self.assertIn("move this one by hand", "; ".join(problems))

    def test_keys_may_have_spaces_round_the_equals_sign(self):
        spaced = lambda t: t.replace("Image=docker.io/library/postgres", "Image = docker.io/library/postgres")  # noqa: E731
        info, problems = migrate.shape(spaced(BEFORE), spaced(AFTER), DB, ["openclaw.quadlets"])
        self.assertEqual(problems, [])
        self.assertEqual(info["image"], "docker.io/library/postgres:20")

    def test_the_commit_touches_only_the_quadlets_and_docs(self):
        self.refused(AFTER, paths=("openclaw.quadlets", "miniflux.env"), want="miniflux.env")
        self.refused(AFTER, paths=("docs/x.md",), want="does not change openclaw.quadlets")

    def test_the_database_must_be_a_unit(self):
        self.refused(AFTER.replace("FileName=miniflux-db", "FileName=other-db"), want="is not a unit")

    def test_the_units_that_need_the_database(self):
        self.assertEqual(migrate.dependents(AFTER, DB), ["miniflux.service"])


class RecordTest(unittest.TestCase):
    def test_the_record_belongs_to_this_pass_and_change(self):
        with tempfile.TemporaryDirectory() as d, patch.object(migrate, "PASS_DIR", pathlib.Path(d)), \
                patch.object(migrate, "PASS", "ma-1"):
            migrate.write_record("c1", backup={"ok": True})
            migrate.write_record("c1", rehearse={"ok": True})
            self.assertEqual(migrate.read_record("c1")["backup"], {"ok": True})
            self.assertTrue(migrate.read_record("c1")["rehearse"]["ok"])
            self.assertEqual(migrate.read_record("c2"), {})
            with patch.object(migrate, "PASS", "ma-2"):
                self.assertEqual(migrate.read_record("c1"), {})

    def test_a_stage_clears_what_the_stages_after_it_wrote(self):
        with tempfile.TemporaryDirectory() as d, patch.object(migrate, "PASS_DIR", pathlib.Path(d)), \
                patch.object(migrate, "PASS", "ma-1"):
            migrate.write_record("c1", stage="cutover", rehearse={"ok": True}, cutover={"ok": True},
                                 stopped=["a.service"])
            record = migrate.write_record("c1", stage="backup", backup={"ok": True})
            self.assertNotIn("rehearse", record)
            self.assertNotIn("cutover", record)
            self.assertEqual(record["stopped"], ["a.service"])

    def test_nothing_acts_after_2315_utc(self):
        late = datetime(2026, 12, 3, 23, 20, tzinfo=timezone.utc)
        real = migrate.time_budget.check_migration_cutoff
        with patch.object(migrate.time_budget, "check_migration_cutoff", lambda: real(now=late)):
            self.assertIn("later pass", migrate.cutoff())
        early = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)
        with patch.object(migrate.time_budget, "check_migration_cutoff", lambda: real(now=early)):
            self.assertEqual(migrate.cutoff(), "")


INFO = {"database": DB, "container": "miniflux-db", "image": "docker.io/library/postgres:20",
        "old_volume": "openclaw_miniflux_db_data_pg19", "volume": "openclaw_miniflux_db_data_pg20",
        "mount": "/var/lib/postgresql", "secret": "miniflux_db_password"}


class Host:
    """Records the host calls the stages make."""
    def __init__(self, receipt=None, err="", stop_err=""):
        self.calls, self.receipt, self.err, self.stop_err = [], receipt, err, stop_err

    def host_json(self, args, timeout):
        self.calls.append(("db-backup", args[0]))
        return self.receipt, self.err

    def systemctl(self, verb, units, timeout=120):
        self.calls.append((verb, tuple(units)))
        return self.stop_err if verb == "stop" else ""


class StageBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(migrate, "PASS_DIR", pathlib.Path(self.tmp.name)),
                        patch.object(migrate, "PASS", "ma-1"),
                        patch.object(migrate.time_budget, "check_migration_cutoff",
                                     lambda: {"ok": True, "reason": ""})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def stub(self, host):
        return [patch.object(migrate, "host_json", host.host_json),
                patch.object(migrate, "systemctl", host.systemctl)]


class StageTest(StageBase):
    def test_the_copy_runs_with_the_apps_stopped_and_before_the_push(self):
        host = Host(receipt={"ok": True, "actual": {"users": 2}})
        with self.stub(host)[0], self.stub(host)[1]:
            why = push_step.cut_over("c1", INFO, ["miniflux.service"])([], [], [])
        self.assertEqual(why, "")
        self.assertEqual(host.calls, [("stop", ("miniflux.service",)), ("db-backup", "cutover")])
        record = migrate.read_record("c1")
        self.assertEqual(record["stopped"], ["miniflux.service"])
        self.assertTrue(record["cutover"]["ok"])

    def test_a_failed_copy_starts_the_apps_again_and_refuses_the_push(self):
        host = Host(receipt={"ok": False}, err="the copy does not match its dump")
        with self.stub(host)[0], self.stub(host)[1]:
            why = push_step.cut_over("c1", INFO, ["miniflux.service"])([], [], [])
        self.assertIn("the copy into openclaw_miniflux_db_data_pg20 failed", why)
        self.assertEqual(host.calls[-1], ("start", ("miniflux.service",)))
        self.assertFalse(migrate.read_record("c1")["cutover"]["ok"])

    def test_apps_that_will_not_stop_refuse_the_push(self):
        host = Host(stop_err="Job failed")
        with self.stub(host)[0], self.stub(host)[1]:
            why = push_step.cut_over("c1", INFO, ["miniflux.service"])([], [], [])
        self.assertIn("could not stop miniflux.service", why)
        self.assertNotIn(("db-backup", "cutover"), host.calls)
        self.assertEqual(host.calls[-1], ("start", ("miniflux.service",)))
        self.assertEqual(migrate.read_record("c1")["stopped"], ["miniflux.service"])

    def test_the_stop_is_recorded_before_it_runs(self):
        seen = []
        host = Host(receipt={"ok": True})
        def systemctl(verb, units, timeout=120):
            seen.append((verb, migrate.read_record("c1").get("stopped")))
            return ""
        with self.stub(host)[0], patch.object(migrate, "systemctl", systemctl):
            push_step.cut_over("c1", INFO, ["miniflux.service"])([], [], [])
        self.assertEqual(seen[0], ("stop", ["miniflux.service"]))

    def test_too_little_step_left_stops_nothing(self):
        host = Host(receipt={"ok": True})
        with self.stub(host)[0], self.stub(host)[1], patch.object(push_step, "budget", lambda t=None: 100):
            why = push_step.cut_over("c1", INFO, ["miniflux.service"])([], [], [])
        self.assertIn("too few", why)
        self.assertEqual(host.calls, [])
        self.assertNotIn("stopped", migrate.read_record("c1"))

    def finish(self, pushed, deployed="applied", on_main=False):
        outputs, host = [], Host()
        def capture(outcome, summary, metadata=None, **_):
            outputs.append((outcome, summary, metadata or {}))
            raise SystemExit(0)
        class Proc:
            returncode = 0
        with self.stub(host)[0], self.stub(host)[1], \
                patch.object(finish_step.deploy, "load_change", lambda cid: {}), \
                patch.object(finish_step.deploy, "read_push_record",
                             lambda cid: {"result": pushed if isinstance(pushed, str)
                                          else "pushed" if pushed else "failed"}), \
                patch.object(finish_step.settle, "deploy_record", lambda cid: (deployed, {}, None)), \
                patch.object(migrate, "host", lambda script, timeout=60: (host.calls.append(("host", script)), Proc())[1]), \
                patch.object(migrate, "volume_exists", lambda volume: True), \
                patch.object(migrate, "on_main", lambda cid, git: on_main), \
                patch.object(migrate, "change_id", lambda: "c1"), \
                patch.object(finish_step, "done", capture):
            with self.assertRaises(SystemExit):
                finish_step.main()
        return outputs[0], host.calls

    def test_finish_with_nothing_stopped_does_nothing(self):
        (outcome, summary, _), calls = self.finish(pushed=True)
        self.assertEqual((outcome, calls), ("pass", []))

    def test_a_copy_that_never_reached_main_is_undone(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        (outcome, summary, _), calls = self.finish(pushed=False, deployed="skipped")
        self.assertEqual(outcome, "pass", summary)
        self.assertIn(("start", ("miniflux.service",)), calls)
        self.assertTrue(any(c[0] == "host" and "volume rm openclaw_miniflux_db_data_pg20" in c[1]
                            for c in calls))

    def test_a_failed_push_that_reached_main_anyway_keeps_the_volume(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        for on_main, want in ((True, "origin/main holds the commit"), (None, "git cannot tell")):
            (outcome, summary, meta), calls = self.finish(pushed=False, deployed="skipped", on_main=on_main)
            self.assertEqual((outcome, meta["gc.failure_class"]), ("fail", "hard"))
            self.assertIn(want, summary)
            self.assertEqual(calls, [])

    def test_a_pushed_migration_that_was_not_installed_keeps_the_apps_stopped(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        (outcome, summary, meta), calls = self.finish(pushed=True, deployed="failed")
        self.assertEqual(outcome, "fail")
        self.assertEqual(meta["gc.failure_class"], "hard")
        self.assertNotIn(("start", ("miniflux.service",)), calls)

    def test_a_push_that_stopped_midway_leaves_everything_for_tao(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        (outcome, summary, meta), calls = self.finish(pushed="pushing", deployed="skipped")
        self.assertEqual(outcome, "fail")
        self.assertIn("not known whether the commit reached main", summary)
        self.assertEqual(calls, [])

    def test_a_push_that_stopped_midway_but_installed_starts_the_apps(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        (outcome, _, _), calls = self.finish(pushed="pushing")
        self.assertEqual(outcome, "pass")
        self.assertEqual(calls, [("start", ("miniflux.service",))])

    def test_an_installed_migration_leaves_the_apps_running(self):
        migrate.write_record("c1", info=INFO, stopped=["miniflux.service"])
        (outcome, _, _), calls = self.finish(pushed=True)
        self.assertEqual(outcome, "pass")
        self.assertEqual(calls, [("start", ("miniflux.service",))])

    def rehearse(self, receipt, err=""):
        outputs, host = [], Host(receipt=receipt, err=err)
        def capture(outcome, summary, metadata=None, **_):
            outputs.append((outcome, summary))
            raise SystemExit(0)
        with self.stub(host)[0], \
                patch.object(rehearse_step.deploy, "load_change", lambda cid: {"title": "Move"}), \
                patch.object(migrate, "change_id", lambda: "c1"), \
                patch.object(rehearse_step, "done", capture):
            with self.assertRaises(SystemExit):
                rehearse_step.main()
        return outputs[0]

    def test_no_rehearsal_without_a_backup(self):
        self.assertEqual(self.rehearse({"ok": True})[0], "skipped")

    def test_a_rehearsal_must_reach_a_major_no_older(self):
        migrate.write_record("c1", info=INFO, backup={"ok": True})
        good = {"ok": True, "from": 190001, "server_version_num": 200000, "actual": {}, "tables": 3}
        self.assertEqual(self.rehearse(good)[0], "pass")
        self.assertTrue(migrate.read_record("c1")["rehearse"]["ok"])
        outcome, summary = self.rehearse(dict(good, server_version_num=180004))
        self.assertEqual(outcome, "fail")
        self.assertIn("older than the live 19", summary)
        self.assertFalse(migrate.read_record("c1")["rehearse"]["ok"])


class BackupStageTest(StageBase):
    def backup(self, units, volumes=(True, False)):
        outputs, ran, worktree = [], [], pathlib.Path(self.tmp.name) / "wt"
        worktree.mkdir(exist_ok=True)
        (worktree / "openclaw.quadlets").write_text(AFTER)
        def git(*args, check=True):
            if args[0] == "rev-list":
                return "abc123"
            if args[0] == "diff":
                return "openclaw.quadlets"
            return BEFORE
        def capture(outcome, summary, metadata=None, **_):
            outputs.append((outcome, summary))
            raise SystemExit(0)
        class Proc:
            returncode, stderr = 0, b""
        exists = iter(volumes)
        receipt = {"ok": True, "created": "2999-01-01T00:00:00+00:00", "artifacts": {"a": "x"}}
        with patch.object(backup_step.deploy, "load_change",
                          lambda cid: {"database": DB, "units": units, "title": "Move"}), \
                patch.object(backup_step.deploy, "RECEIPT", ("b", {})), \
                patch.object(backup_step.deploy, "WORKTREE", str(worktree)), \
                patch.object(backup_step.deploy, "verify_worktree", lambda: None), \
                patch.object(backup_step.deploy, "git", git), \
                patch.object(migrate, "volume_exists", lambda volume: next(exists)), \
                patch.object(migrate, "host", lambda script, timeout=60: (ran.append(script), Proc())[1]), \
                patch.object(migrate, "host_json", lambda args, timeout: (ran.append(args[0]), (receipt, ""))[1]), \
                patch.object(migrate, "change_id", lambda: "c1"), \
                patch.object(backup_step, "done", capture):
            with self.assertRaises(SystemExit):
                backup_step.main()
        return outputs[0], ran

    def test_a_migration_backs_up_and_reads_back(self):
        (outcome, summary), ran = self.backup("miniflux-db.service,miniflux.service")
        self.assertEqual(outcome, "pass", summary)
        self.assertEqual(ran, ["systemctl --user start db-logical-backup.service", "verify"])
        record = migrate.read_record("c1")
        self.assertTrue(record["backup"]["readback_ok"])
        self.assertEqual(record["dependents"], ["miniflux.service"])
        self.assertEqual(record["info"]["volume"], "openclaw_miniflux_db_data_pg20")

    def test_every_unit_that_needs_the_database_is_named(self):
        (outcome, summary), ran = self.backup("miniflux-db.service")
        self.assertEqual(outcome, "skipped")
        self.assertIn("miniflux.service", summary)
        self.assertEqual(ran, [])

    def test_the_new_volume_must_not_exist(self):
        (outcome, summary), _ = self.backup("miniflux-db.service,miniflux.service", (True, True))
        self.assertEqual(outcome, "skipped")
        self.assertIn("exists already", summary)


class DbFreshnessTest(unittest.TestCase):
    def test_db_freshness_classifies_minor_and_major_and_forbids_autoupdate(self):
        res = dbf.classify_db_candidates(
            "readeck-db.service", "postgres", "17.2-alpine",
            ["17.2-alpine", "17.4-alpine", "18.1-alpine", "18.0-rc1-alpine"],
        )
        self.assertEqual(res["newest_minor"], "17.4-alpine")
        self.assertEqual(res["next_major"], "18.1-alpine")
        self.assertEqual(res["minor_class"], "version-bump")
        self.assertEqual(res["major_class"], "migration")

        probs = dbf.forbid_db_autoupdate({
            "readeck-db.service": {"image": "docker.io/library/postgres:17", "auto_update": "registry"},
            "readeck.service": {"image": "codeberg.org/readeck/readeck:latest", "auto_update": "registry"},
        })
        self.assertEqual(len(probs), 1)
        self.assertIn("readeck-db.service", probs[0])


if __name__ == "__main__":
    unittest.main()
