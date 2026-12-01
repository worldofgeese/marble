#!/usr/bin/env python3
"""The Zerobyte jobs run on staggered slots, not all at 03:00 (bead 832c.8.2).

All 17 enabled jobs used to fire at `0 3 * * *` Europe/Copenhagen, so 17 restic
SFTP sessions opened against mother within the same three seconds and the
first one lost the race ("Daily failed. Scheduling retry"). The desired
schedule lives in `assets/zerobyte-schedules.json` and is applied by
`zerobyte.py schedules`; the checks below pin the stagger and the applier's
diff so a later edit cannot quietly bring the burst back.

No API, no key, no container: the live job list is built in memory.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("zerobyte_schedules", ASSETS / "zerobyte.py")
zerobyte = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zerobyte)

SCHEDULES = ASSETS / "zerobyte-schedules.json"

# Measured on the live instance on 2026-11-30: every job at `0 3 * * *`, each
# run 10-40 s, 17 enabled jobs plus two disabled ones (the disabled Mother
# Recovery checkpoints and a retired one-shot PG proof job, which the file does
# not schedule).
BURST_CRON = "0 3 * * *"
DAILY_NAMES = [
    "OpenClaw Data - Daily", "FoundryVTT Data - Daily", "Readeck Data - Daily",
    "Database Logical Backups - Daily", "Spacebot Data - Daily", "Wiki Vault - Daily",
    "Hermes Data - Daily", "Meridian Data - Daily", "Copyparty Data - Daily",
    "Copyparty Config - Daily", "Ignis App - Daily", "Ignis Data - Daily",
    "Forgejo Runner Data - Daily", "Home Assistant Config - Daily",
    "Mother Recovery - Checkpoints", "Garage Metadata - Daily", "Garage Data - Daily",
    "Marble Dolt Backup - Daily", "Marble Passes - Daily", "Vaultwarden Data - Daily",
]
# The disabled Mother checkpoint job keeps the cron its approved binding hashes
# (mother_checkpoint.py); the stagger rewrote it once and failed the checkpoint
# (bead home-manager-832c.8.9).
PINNED = "Mother Recovery - Checkpoints"
PINNED_CRON = "0 3 * * *"
RETIRED = "PG logical one-shot proof 20261126-f25e2a49"
REPOSITORY_ID = "019edf3d-65b0-7000-ab81-5d0487178f4d"

EXPECTED_CRON = [
    "0 3 * * *", "6 3 * * *", "12 3 * * *", "18 3 * * *", "24 3 * * *",
    "30 3 * * *", "36 3 * * *", "42 3 * * *", "48 3 * * *", "54 3 * * *",
    "0 4 * * *", "6 4 * * *", "12 4 * * *", "18 4 * * *", PINNED_CRON,
    "30 4 * * *", "36 4 * * *", "42 4 * * *", "48 4 * * *", "54 4 * * *",
]
# Added after the burst was fixed: the pre-update copies of the migrating
# apps' volumes, local 00:00-00:20 (bead home-manager-832c.11.28.2.1.1). The
# live list above predates them, so a plan against it creates exactly these.
PRE_UPDATE_NAMES = [
    "Database Logical Backups - Pre-update", "OpenClaw Data - Pre-update",
    "Readeck Data - Pre-update", "Home Assistant Config - Pre-update",
    "Vaultwarden Data - Pre-update",
]
PRE_UPDATE_CRON = ["0 0 * * *", "5 0 * * *", "10 0 * * *", "15 0 * * *", "20 0 * * *"]
ALL_NAMES = DAILY_NAMES + PRE_UPDATE_NAMES
ALL_CRON = EXPECTED_CRON + PRE_UPDATE_CRON
CREATED = PRE_UPDATE_NAMES
# Jobs whose cron already matches the burst: slot 0 and the pinned job.
UNCHANGED = {0, DAILY_NAMES.index(PINNED)}
UPDATED = len(DAILY_NAMES) - len(UNCHANGED)


def raw():
    with SCHEDULES.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def live_jobs(cron=BURST_CRON, names=DAILY_NAMES, crons=None):
    """The live job list as the API returns it, before the fix; with `crons`
    (one per name) as it is once the plan is applied."""
    jobs = []
    for number, name in enumerate(names, start=1):
        if crons is not None:
            cron = crons[number - 1]
        jobs.append({"id": number, "shortId": f"job{number}", "name": name,
                     "volumeId": 1, "repositoryId": REPOSITORY_ID,
                     "enabled": name != "Mother Recovery - Checkpoints",
                     "cronExpression": cron,
                     "retentionPolicy": {"keepLast": 3, "keepDaily": 7,
                                         "keepWeekly": 4, "keepMonthly": 6},
                     "excludePatterns": [], "oneFileSystem": False,
                     "lastBackupAt": 1796004998511, "lastBackupStatus": "success",
                     "lastBackupError": None, "nextBackupAt": 1796090400000,
                     "createdAt": 1781862329000, "updatedAt": 1796004998511,
                     "volume": {"id": 1, "shortId": "YfPVngAR",
                                "name": "OpenClaw Data"}})
    jobs.append({"id": 20, "shortId": "ukQrVv-m", "name": RETIRED, "enabled": False,
                 "cronExpression": "", "retentionPolicy": {"keepLast": 7}})
    return jobs


def applied_jobs():
    """Every declared job at its planned cron, plus the retired one-shot."""
    return live_jobs(names=ALL_NAMES, crons=ALL_CRON)


def http_error(code, payload):
    """An HTTPError the way urllib raises it, body included."""
    return urllib.error.HTTPError(
        "http://zerobyte:4096/api/v1", code, "Bad Request", {},
        io.BytesIO(json.dumps(payload).encode("utf-8")))


def assert_rejected(case, data):
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "schedules.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        with case.assertRaises(zerobyte.ScheduleError):
            zerobyte.load_schedule_plan(path)


class FakeApi:
    """Records calls and enforces the schema the live API enforces.

    Measured live on 2026-11-30: PATCH is a full-object update. A body holding
    only the changed fields is rejected 400 with `path: ["repositoryId"]`; a
    body holding the GET'd job merged with the change is accepted.
    """

    def __init__(self, volumes=None, repositories=None, jobs=None):
        self.calls = []
        self.volumes = volumes if volumes is not None else [
            {"id": 1, "shortId": "YfPVngAR", "name": "OpenClaw Data"},
            {"id": 4, "shortId": "nCEUKVlE", "name": "Database Logical Backups"},
            {"id": 18, "shortId": "W8GaQvDr", "name": "Mother Recovery Staging"},
            {"id": 3, "shortId": "rdkData1", "name": "Readeck Data"},
            {"id": 16, "shortId": "haConfig", "name": "Home Assistant Config"},
            {"id": 22, "shortId": "vwData01", "name": "Vaultwarden Data"},
        ]
        self.repositories = repositories if repositories is not None else [
            {"id": REPOSITORY_ID, "name": "Mother NAS"},
            {"id": "01a19715-488c-7560-acac-de7971b772a8", "name": "Mother Recovery (l-k)"},
        ]
        self.jobs = {job["shortId"]: dict(job)
                     for job in (live_jobs() if jobs is None else jobs)}

    def __call__(self, method, path, key, stream=False, timeout=None, body=None):
        self.calls.append({"method": method, "path": path, "body": body})
        if path == "/volumes":
            return self.volumes
        if path == "/repositories":
            return self.repositories
        if path == "/backups" and method == "POST":
            short = f"new{len(self.jobs) + 1}"
            self.jobs[short] = {"id": len(self.jobs) + 100, "shortId": short,
                                "name": body["name"], "enabled": body["enabled"],
                                "cronExpression": body["cronExpression"],
                                "repositoryId": body["repositoryId"]}
            return dict(self.jobs[short])
        if path.startswith("/backups/"):
            job = self.jobs.get(path.rsplit("/", 1)[1])
            if job is None:
                raise http_error(404, {"error": "not found", "success": False})
            if method == "GET":
                return dict(job)
            if method == "PATCH":
                if not isinstance(body, dict) or not body.get("repositoryId"):
                    raise http_error(400, {
                        "data": body or {},
                        "error": [{"expected": "string", "code": "invalid_type",
                                   "path": ["repositoryId"],
                                   "message": "Invalid input: expected string, "
                                              "received undefined"}],
                        "success": False})
                job.update(body)
                return dict(job)
        return None


class StaggerTest(unittest.TestCase):
    def test_every_job_has_its_own_slot(self):
        plan = zerobyte.load_schedule_plan(SCHEDULES)
        self.assertEqual([job["cron"] for job in plan["jobs"]], ALL_CRON)
        self.assertEqual([job["name"] for job in plan["jobs"]], ALL_NAMES)

    def test_slots_are_at_least_five_minutes_apart(self):
        plan = zerobyte.load_schedule_plan(SCHEDULES)
        self.assertGreaterEqual(plan["slotMinutes"], 5)
        self.assertLessEqual(plan["slotMinutes"], 10)
        for group in ("daily", "preUpdate"):
            minutes = [int(cron.split()[1]) * 60 + int(cron.split()[0])
                       for cron in (job["cron"] for job in plan["jobs"]
                                    if job["group"] == group and not job["pinned"])]
            gaps = [later - earlier for earlier, later in zip(minutes, minutes[1:])]
            self.assertTrue(gaps and all(gap >= 5 for gap in gaps), (group, gaps))

    def test_no_two_jobs_share_a_minute(self):
        plan = zerobyte.load_schedule_plan(SCHEDULES)
        crons = [job["cron"] for job in plan["jobs"] if job["enabled"]]
        self.assertEqual(len(crons), len(set(crons)))

    def test_the_whole_window_stays_in_the_night(self):
        plan = zerobyte.load_schedule_plan(SCHEDULES)
        last = [job for job in plan["jobs"] if job["group"] == "daily"][-1]["cron"].split()
        self.assertLess(int(last[1]), zerobyte.NIGHT_END_HOUR)
        # The dumps this burst reads are written 21:40-00:50 UTC (the logical
        # dump before and with podman auto-update, Garage 00:45, Dolt 00:50),
        # so the first slot must still be after them.
        self.assertGreaterEqual(plan["startHour"], 2)

    def test_the_file_declares_every_live_daily_job(self):
        declared = {job["name"] for job in raw()["jobs"]}
        declared |= {job["name"] for job in raw()["preUpdate"]["jobs"]}
        self.assertEqual(declared, set(ALL_NAMES))
        self.assertNotIn(RETIRED, declared)

    def test_every_migrating_volume_has_a_pre_update_copy(self):
        # assets/migrating-units.json: each volume a migrate-on-start app needs
        # is copied in the pre-update group, and listed there as an alternative.
        units = json.loads((ASSETS / "migrating-units.json").read_text())["units"]
        pre = {job["volume"]: job["name"] for job in raw()["preUpdate"]["jobs"]}
        for unit, row in units.items():
            self.assertTrue(row["backups"], unit)
            for volume in {spec["volume"] for spec in row["backups"]}:
                self.assertIn(volume, pre, unit)
                self.assertIn({"job": pre[volume], "volume": volume}, row["backups"], unit)

    def test_only_the_dump_volume_reads_its_manifest_back(self):
        plan = zerobyte.load_schedule_plan(SCHEDULES)
        manifest = {job["name"] for job in plan["jobs"] if job["receipt"] == "dump-manifest"}
        self.assertEqual(manifest, {"Database Logical Backups - Daily",
                                    "Database Logical Backups - Pre-update"})
        self.assertEqual(zerobyte.receipt_contract("OpenClaw Data - Pre-update", SCHEDULES),
                         "snapshot")
        with self.assertRaises(zerobyte.ReceiptError):
            zerobyte.receipt_contract("PG logical one-shot proof", SCHEDULES)

    def test_a_dump_job_without_the_manifest_receipt_is_rejected(self):
        broken = json.loads(json.dumps(raw()))
        del broken["preUpdate"]["jobs"][0]["receipt"]
        assert_rejected(self, broken)
        broken = json.loads(json.dumps(raw()))
        broken["preUpdate"]["jobs"][1]["receipt"] = "dump-manifest"
        assert_rejected(self, broken)

    def test_a_pre_update_slot_past_local_one_is_rejected(self):
        broken = json.loads(json.dumps(raw()))
        broken["preUpdate"]["slotMinutes"] = 20
        assert_rejected(self, broken)
        broken = json.loads(json.dumps(raw()))
        broken["preUpdate"]["startHour"] = 1
        assert_rejected(self, broken)

    def test_timezone_matches_the_container(self):
        self.assertEqual(raw()["timezone"], "Europe/Copenhagen")

    def test_the_file_carries_no_secrets(self):
        text = SCHEDULES.read_text(encoding="utf-8").lower()
        for word in ("password", "token", "secret", "privatekey", "apikey"):
            self.assertNotIn(word, text)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = zerobyte.load_schedule_plan(SCHEDULES)

    def test_the_burst_becomes_one_update_per_later_slot(self):
        planned = zerobyte.plan_schedule_changes(self.plan, live_jobs())
        actions = [change["action"] for change in planned["changes"]]
        self.assertEqual([change["name"] for change in planned["changes"]
                          if change["action"] == "create"], CREATED)
        self.assertEqual(actions.count("update"), UPDATED)
        self.assertNotIn(PINNED, [change["name"] for change in planned["changes"]])
        self.assertEqual(planned["stale"], [RETIRED])

    def test_an_applied_schedule_plans_nothing(self):
        planned = zerobyte.plan_schedule_changes(self.plan, applied_jobs())
        self.assertEqual(planned["changes"], [])
        self.assertEqual(planned["stale"], [RETIRED])

    def test_a_missing_job_is_created_once(self):
        jobs = [job for job in applied_jobs() if job["name"] != "OpenClaw Data - Daily"]
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        creates = [change for change in planned["changes"] if change["action"] == "create"]
        self.assertEqual([change["name"] for change in creates], ["OpenClaw Data - Daily"])
        self.assertEqual(creates[0]["cron"], "0 3 * * *")
        self.assertEqual(creates[0]["volume"], "OpenClaw Data")

    def test_a_renamed_live_job_is_not_duplicated(self):
        jobs = [dict(job, name=job["name"] + " (old)") for job in live_jobs()]
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        creates = [change["name"] for change in planned["changes"]
                   if change["action"] == "create"]
        self.assertEqual(len(creates), len(ALL_NAMES))
        # Every renamed job and the retired one-shot are reported, none deleted.
        self.assertEqual(len(planned["stale"]), len(DAILY_NAMES) + 1)

    def test_the_pinned_mother_job_is_held_at_its_approved_cron(self):
        # The live state after the first stagger apply: Mother moved to its
        # slot (24 4). The applier must move it back, and only it.
        jobs = [dict(job, cronExpression=cron) for job, cron in zip(applied_jobs(), ALL_CRON)]
        jobs[DAILY_NAMES.index(PINNED)]["cronExpression"] = "24 4 * * *"
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        self.assertEqual([(c["name"], c["fields"]) for c in planned["changes"]],
                         [(PINNED, {"cronExpression": PINNED_CRON})])

    def test_an_enabled_job_cannot_pin_its_cron(self):
        broken = dict(raw())
        broken["jobs"] = [dict(job, pinnedCron="0 3 * * *") if job["name"] == "Wiki Vault - Daily"
                          else job for job in broken["jobs"]]
        assert_rejected(self, broken)

    def test_duplicate_live_names_fail_closed(self):
        jobs = live_jobs() + [dict(live_jobs()[0])]
        with self.assertRaises(zerobyte.ScheduleError):
            zerobyte.plan_schedule_changes(self.plan, jobs)

    def test_a_file_that_repeats_a_job_is_rejected(self):
        broken = dict(raw())
        broken["jobs"] = broken["jobs"] + [broken["jobs"][0]]
        path = Path(self.id().replace(".", "_") + ".json")
        try:
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(zerobyte.ScheduleError):
                zerobyte.load_schedule_plan(path)
        finally:
            path.unlink(missing_ok=True)

    def test_a_slot_past_the_night_window_is_rejected(self):
        broken = dict(raw(), slotMinutes=10, startHour=5)
        broken["jobs"] = broken["jobs"][:8]
        path = Path(self.id().replace(".", "_") + ".json")
        try:
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(zerobyte.ScheduleError):
                zerobyte.load_schedule_plan(path)
        finally:
            path.unlink(missing_ok=True)

    def test_a_tighter_slot_than_five_minutes_is_rejected(self):
        broken = dict(raw(), slotMinutes=1)
        path = Path(self.id().replace(".", "_") + ".json")
        try:
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(zerobyte.ScheduleError):
                zerobyte.load_schedule_plan(path)
        finally:
            path.unlink(missing_ok=True)


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.plan = zerobyte.load_schedule_plan(SCHEDULES)

    def test_an_update_merges_the_change_into_the_job_it_read(self):
        api = FakeApi()
        planned = zerobyte.plan_schedule_changes(self.plan, live_jobs())
        applied = zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key",
                                                 call_fn=api)
        patches = [call for call in api.calls if call["method"] == "PATCH"]
        self.assertEqual(len(patches), UPDATED)
        first = patches[0]["body"]
        self.assertEqual(first["cronExpression"], "6 3 * * *")
        self.assertEqual(first["repositoryId"], REPOSITORY_ID)
        self.assertEqual(first["name"], "FoundryVTT Data - Daily")
        self.assertEqual(first["retentionPolicy"]["keepDaily"], 7)
        self.assertIs(first["oneFileSystem"], False)
        self.assertEqual(set(first) & zerobyte.READ_ONLY_FIELDS, set())
        self.assertEqual(patches[0]["path"], "/backups/job2")
        # One read per changed job, immediately before its write.
        reads = [call["path"] for call in api.calls
                 if call["method"] == "GET" and call["path"].startswith("/backups/")]
        self.assertEqual(reads, [f"/backups/job{number + 1}"
                                 for number in range(len(DAILY_NAMES)) if number not in UNCHANGED])
        posts = [call["body"]["name"] for call in api.calls if call["method"] == "POST"]
        self.assertEqual(posts, CREATED)
        self.assertEqual(len(applied), UPDATED + len(CREATED))

    def test_a_rejected_write_reports_the_server_body(self):
        # A job the server returns without repositoryId: the merge cannot invent
        # one, so the PATCH is rejected exactly like the live 400 was.
        bare = [{name: value for name, value in job.items() if name != "repositoryId"}
                for job in live_jobs()]
        api = FakeApi(jobs=bare)
        planned = zerobyte.plan_schedule_changes(self.plan, live_jobs())
        with self.assertRaises(zerobyte.ScheduleError) as raised:
            zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key",
                                            call_fn=api)
        message = str(raised.exception)
        self.assertIn("HTTP 400", message)
        self.assertIn("repositoryId", message)
        self.assertIn("invalid_type", message)

    def test_a_create_resolves_volume_and_repository_by_name(self):
        api = FakeApi()
        jobs = [job for job in applied_jobs() if job["name"] != "OpenClaw Data - Daily"]
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key", call_fn=api)
        posts = [call for call in api.calls if call["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["path"], "/backups")
        self.assertEqual(posts[0]["body"]["volumeId"], "YfPVngAR")
        self.assertEqual(posts[0]["body"]["repositoryId"],
                         "019edf3d-65b0-7000-ab81-5d0487178f4d")
        self.assertEqual(posts[0]["body"]["cronExpression"], "0 3 * * *")
        self.assertEqual(posts[0]["body"]["retentionPolicy"]["keepDaily"], 7)

    def test_an_unknown_volume_fails_before_any_write(self):
        api = FakeApi(volumes=[])
        jobs = [job for job in live_jobs() if job["name"] != "OpenClaw Data - Daily"]
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        with self.assertRaises(zerobyte.ScheduleError):
            zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key",
                                            call_fn=api)
        self.assertFalse([call for call in api.calls if call["method"] in ("POST", "PATCH")])

    def test_an_unknown_repository_fails_before_any_write(self):
        api = FakeApi(repositories=[])
        jobs = [job for job in live_jobs() if job["name"] != "OpenClaw Data - Daily"]
        planned = zerobyte.plan_schedule_changes(self.plan, jobs)
        with self.assertRaises(zerobyte.ScheduleError):
            zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key",
                                            call_fn=api)
        self.assertFalse([call for call in api.calls if call["method"] in ("POST", "PATCH")])


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.plan = zerobyte.load_schedule_plan(SCHEDULES)

    def test_verify_reports_the_cron_each_job_now_has(self):
        api = FakeApi()
        planned = zerobyte.plan_schedule_changes(self.plan, live_jobs())
        zerobyte.apply_schedule_changes(self.plan, planned["changes"], "key", call_fn=api)
        report = zerobyte.verify_schedule(self.plan, list(api.jobs.values()))
        self.assertTrue(report["ok"])
        self.assertEqual([job["cron"] for job in report["jobs"]], ALL_CRON)

    def test_verify_fails_before_the_stagger_is_applied(self):
        report = zerobyte.verify_schedule(self.plan, live_jobs())
        self.assertFalse(report["ok"])
        self.assertTrue(report["jobs"][0]["ok"])  # slot 0 already fires at 03:00
        self.assertFalse(report["jobs"][1]["ok"])

    def test_verify_reports_a_missing_job(self):
        jobs = [job for job in live_jobs() if job["name"] != "Garage Data - Daily"]
        report = zerobyte.verify_schedule(self.plan, jobs)
        self.assertFalse(report["ok"])
        missing = [job for job in report["jobs"]
                   if job["name"] == "Garage Data - Daily"][0]
        self.assertIsNone(missing["cron"])
        self.assertFalse(missing["ok"])


class CommandTest(unittest.TestCase):
    def test_a_bad_flag_is_usage(self):
        self.assertEqual(zerobyte.schedules_command(["--nope"]), 2)

    def test_a_missing_file_is_an_error_not_a_traceback(self):
        with self.assertRaises(OSError):
            zerobyte.load_schedule_plan(Path("/nonexistent/zerobyte-schedules.json"))

    def test_apply_then_verify_prints_the_new_crons(self):
        api = FakeApi()

        def fake_call(method, path, key, stream=False, timeout=None, body=None):
            if path == "/backups" and method == "GET":
                return [dict(job) for job in api.jobs.values()]
            return api(method, path, key, body=body)

        with tempfile.NamedTemporaryFile("w", suffix=".key") as handle:
            handle.write("test-key")
            handle.flush()
            out = io.StringIO()
            with mock.patch.object(zerobyte, "call", fake_call), \
                    mock.patch.object(zerobyte, "KEY", Path(handle.name)), \
                    contextlib.redirect_stdout(out):
                code = zerobyte.schedules_command(["--apply", "--verify"])
        self.assertEqual(code, 0)
        printed = json.loads(out.getvalue())
        self.assertTrue(printed["applied"])
        self.assertEqual(len(printed["changes"]), UPDATED + len(CREATED))
        self.assertTrue(printed["verify"]["ok"])
        self.assertEqual([job["cron"] for job in printed["verify"]["jobs"]],
                         ALL_CRON)


if __name__ == "__main__":
    unittest.main()
