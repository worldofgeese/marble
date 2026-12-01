#!/usr/bin/env python3
"""Stub-only tests for the Zerobyte async receipt contract.

No API, no key, no PostgreSQL, no native CLI. All state is built in memory.
"""
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("zerobyte_receipt", ASSETS / "zerobyte.py")
zerobyte = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zerobyte)

JOB = "ukQrVv-m"
TASK = "task-1"
SNAPSHOT = "abcdef12"
RECORDED = Path(__file__).resolve().parent / "fixtures" / "zerobyte-verify-cXsJwHkt.json"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def state():
    files = {name: (name + "-bytes").encode("ascii")
             for name in sorted(zerobyte.REQUIRED_ARTIFACTS)}
    manifest = {name: sha(data) for name, data in files.items()}
    job = {"shortId": JOB, "id": 20, "repository": {"shortId": "repo-one"},
           "lastBackupStatus": "success", "lastBackupAt": 2000}
    task = {"id": TASK, "kind": "backup", "status": "succeeded", "createdAt": 990,
            "input": {"kind": "backup", "scheduleId": 20, "scheduleShortId": JOB},
            "startedAt": 1000, "finishedAt": 2000,
            "result": {"kind": "backup", "exitCode": 0, "warningDetails": None,
                       "result": {"snapshot_id": SNAPSHOT, "manifest": manifest}}}
    snapshots = [{"short_id": SNAPSHOT, "time": 2000, "tags": [JOB]}]
    history = [{"id": TASK}]
    return [job, task, snapshots, files, history]


def verify(state_values):
    job, task, snapshots, files, history = state_values
    return zerobyte.verify_receipt(JOB, job, task, TASK, snapshots, files,
                                   history=history, repository="repo-one")


def archive(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return out.getvalue()


class ReceiptTest(unittest.TestCase):
    def test_accepts_exact_task_linked_receipt(self):
        receipt = verify(state())
        self.assertEqual(receipt["job"], JOB)
        self.assertEqual(receipt["job_id"], 20)
        self.assertEqual(receipt["taskId"], TASK)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["snapshot"], SNAPSHOT)
        self.assertEqual(receipt["artifacts"], {
            name: sha(data) for name, data in state()[3].items()})

    def test_warning_and_old_snapshot_are_rejected(self):
        values = state()
        values[0]["lastBackupStatus"] = "warning"
        values[2][0]["time"] = 1000
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_warning_task_is_rejected_even_with_fresh_snapshot(self):
        values = state()
        values[1]["status"] = "warning"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_stale_receipt_rejected_when_newer_snapshot_exists(self):
        values = state()
        values[2].append({"short_id": "99999999", "time": 3000, "tags": [JOB]})
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_foreign_or_missing_or_duplicate_task_id_rejected(self):
        values = state()
        values[1]["id"] = "task-other"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        del values[1]["id"]
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        values[4].append({"id": TASK})
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_wrong_job_or_repository_is_rejected(self):
        values = state()
        values[0]["shortId"] = "other-job"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        values[0]["repository"]["shortId"] = "other-repo"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_failed_exit_code_or_warning_detail_is_rejected(self):
        values = state()
        values[1]["result"]["exitCode"] = 1
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        values[1]["result"]["warningDetails"] = {"code": "retry"}
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_unrelated_only_archive_is_rejected(self):
        values = state()
        values[3] = {"unrelated.txt": b"x"}
        values[1]["result"]["result"]["manifest"] = {"unrelated.txt": sha(b"x")}
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_incomplete_or_changed_read_back_is_rejected(self):
        values = state()
        del values[3]["catalog.sql"]
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        values[3]["catalog.sql"] = b"corrupt"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)
        values = state()
        values[3]["unrelated.txt"] = b"extra"
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_unbounded_or_traversing_manifest_is_rejected(self):
        values = state()
        values[3] = {"../escape": values[3]["catalog.sql"]}
        values[1]["result"]["result"]["manifest"] = {
            "../escape": sha(values[3]["../escape"])}
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)

    def test_job_change_during_read_back_is_rejected(self):
        values = state()
        with self.assertRaises(zerobyte.ReceiptError):
            zerobyte.verify_receipt(JOB, values[0], values[1], TASK, values[2],
                                    values[3], history=values[4], after={"shortId": JOB})

    def test_old_task_before_not_before_is_rejected(self):
        values = state()
        with self.assertRaises(zerobyte.ReceiptError):
            zerobyte.verify_receipt(JOB, values[0], values[1], TASK, values[2],
                                    values[3], history=values[4], not_before=1500)


class ArtifactSetTest(unittest.TestCase):
    def test_every_live_database_has_native_artifacts(self):
        self.assertEqual(set(zerobyte.DATABASES), {
            "readeck", "miniflux", "tracearr", "joshu",
            "blot-redis", "tracearr-redis"})
        for name in zerobyte.REDIS_DATABASES:
            self.assertIn(f"{name}.rdb", zerobyte.REQUIRED_ARTIFACTS)
            self.assertIn(f"{name}.info.json", zerobyte.REQUIRED_ARTIFACTS)
            self.assertNotIn(f"{name}.dump", zerobyte.REQUIRED_ARTIFACTS)
        for name in set(zerobyte.DATABASES) - zerobyte.REDIS_DATABASES:
            self.assertIn(f"{name}.dump", zerobyte.REQUIRED_ARTIFACTS)
            self.assertIn(f"{name}.bundle", zerobyte.REQUIRED_ARTIFACTS)
            self.assertNotIn(f"{name}.rdb", zerobyte.REQUIRED_ARTIFACTS)

    def test_a_missing_native_artifact_is_rejected(self):
        values = state()
        del values[3]["tracearr-redis.rdb"]
        with self.assertRaises(zerobyte.ReceiptError):
            verify(values)


class AsyncContractTest(unittest.TestCase):
    def test_submit_records_task_without_waiting(self):
        with patch.object(zerobyte, "call", return_value={"taskId": TASK}) as call:
            self.assertEqual(zerobyte.submit(JOB, "key"), TASK)
        call.assert_called_once_with("POST", f"/backups/{JOB}/run", "key",
                                     timeout=zerobyte.SUBMIT_TIMEOUT)
        self.assertEqual(zerobyte.PENDING_EXIT, 4)  # never a success exit code
        self.assertLess(zerobyte.SUBMIT_TIMEOUT, 270)  # run-step.py's deadline

    def test_lost_ack_is_never_retried(self):
        with patch.object(zerobyte, "call", return_value={}) as call:
            with self.assertRaises(zerobyte.ReceiptError):
                zerobyte.submit(JOB, "key")
        self.assertEqual(call.call_count, 1)

    def test_verify_reads_exact_task_endpoint_and_fetches_manifest(self):
        job, task, snapshots, files, _ = state()
        calls = []
        history = {"items": [{"id": TASK, "status": "succeeded", "outcome": "success",
                              "createdAt": 990, "target": {
                                  "kind": "backupSchedule", "scheduleShortId": JOB}}],
                   "page": 1, "totalPages": 1}

        def fake_call(method, path, key, stream=False, timeout=zerobyte.READ_TIMEOUT):
            calls.append((method, path, stream))
            if path == f"/backups/{JOB}":
                return job
            if path == f"/tasks/{TASK}":
                return task
            if path == "/tasks/history?kind=backup&page=1":
                return history
            if path == f"/repositories/repo-one/snapshots?backupId={JOB}":
                return snapshots
            if path.startswith(f"/repositories/repo-one/snapshots/{SNAPSHOT}/dump"):
                self.assertTrue(stream)
                return io.BytesIO(archive(files))
            raise AssertionError(f"unexpected API path {path}")

        with patch.object(zerobyte, "call", side_effect=fake_call):
            receipt = zerobyte.verify_command(JOB, "key", TASK)
        self.assertEqual(receipt["taskId"], TASK)
        self.assertIn(("GET", f"/tasks/{TASK}", False), calls)
        self.assertIn(("GET", f"/backups/{JOB}", False), calls)
        self.assertNotIn(("POST", f"/backups/{JOB}/run", False), calls)


def recorded_api(recorded, files):
    """A fake `call` serving the recorded live payloads (11.28.2.1)."""
    repo = recorded["job"]["repository"]["shortId"]
    task = recorded["task"]
    snapshot = task["result"]["result"]["snapshot_id"]

    def fake_call(method, path, key, stream=False, timeout=zerobyte.READ_TIMEOUT):
        if method != "GET":
            raise AssertionError(f"verify must not {method} {path}")
        if path == f"/backups/{recorded['job']['shortId']}":
            return json.loads(json.dumps(recorded["job"]))
        if path == f"/tasks/{task['id']}":
            return json.loads(json.dumps(task))
        if path == "/tasks/history?kind=backup&page=1":
            return json.loads(json.dumps(recorded["history_page"]))
        if path.startswith("/tasks/history?kind=backup&page="):
            return {"items": [], "page": int(path.rsplit("=", 1)[1]),
                    "totalPages": recorded["history_page"]["totalPages"]}
        if path == f"/repositories/{repo}/snapshots?backupId={recorded['job']['shortId']}":
            return json.loads(json.dumps(recorded["snapshots"]))
        if path.startswith(f"/repositories/{repo}/snapshots/{snapshot}/dump"):
            return io.BytesIO(archive(files))
        raise AssertionError(f"unexpected API path {path}")
    return fake_call


class RecordedPayloadTest(unittest.TestCase):
    """Live shapes recorded from Zerobyte on 2026-12-01, artifact bytes synthetic.

    The job object has no `tasks` key; history lives at /tasks/history, the
    manifest is the snapshot's own manifest.json, and lastBackupAt lands a few
    ms after the task finishes.
    """

    def setUp(self):
        self.recorded = json.loads(RECORDED.read_text())
        artifacts = {name: (name + "-bytes").encode("ascii")
                     for name in self.recorded["manifest_artifacts"]}
        manifest = {"format": 1, "artifacts": {n: sha(d) for n, d in artifacts.items()}}
        self.files = dict(artifacts, **{"manifest.json": json.dumps(manifest).encode()})
        self.job = self.recorded["job"]["shortId"]
        self.task = self.recorded["task"]["id"]

    def run_verify(self):
        with patch.object(zerobyte, "call",
                          side_effect=recorded_api(self.recorded, self.files)):
            return zerobyte.verify_command(self.job, "key", self.task)

    def test_job_object_has_no_task_history(self):
        self.assertNotIn("tasks", self.recorded["job_keys"])

    def test_recorded_payload_yields_a_receipt(self):
        receipt = self.run_verify()
        self.assertEqual(receipt["taskId"], self.task)
        self.assertEqual(receipt["job"], "cXsJwHkt")
        self.assertEqual(receipt["job_id"], 4)
        self.assertTrue(receipt["snapshot"].startswith("1119e1c4"))
        self.assertEqual(set(receipt["artifacts"]), set(self.files))

    def test_warning_outcome_in_history_is_rejected(self):
        for item in self.recorded["history_page"]["items"]:
            if item["id"] == self.task:
                item["outcome"] = "warning"
        with self.assertRaises(zerobyte.ReceiptError):
            self.run_verify()

    def test_duplicate_history_entry_is_rejected(self):
        items = self.recorded["history_page"]["items"]
        items.append(next(i for i in items if i["id"] == self.task))
        with self.assertRaises(zerobyte.ReceiptError):
            self.run_verify()

    def test_tampered_artifact_is_rejected(self):
        self.files["joshu.dump"] = b"tampered"
        with self.assertRaises(zerobyte.ReceiptError):
            self.run_verify()

    def test_artifact_missing_from_manifest_is_rejected(self):
        manifest = json.loads(self.files["manifest.json"])
        del manifest["artifacts"]["joshu.dump"]
        self.files["manifest.json"] = json.dumps(manifest).encode()
        with self.assertRaises(zerobyte.ReceiptError):
            self.run_verify()

    def test_history_pages_until_the_task_is_passed(self):
        newer = [{"id": f"n{i}", "createdAt": 1796097413122 + 10 + i,
                  "target": {"kind": "backupSchedule", "scheduleShortId": "other"}}
                 for i in range(25)]
        pages = {1: {"items": newer, "totalPages": 5},
                 2: self.recorded["history_page"] | {"totalPages": 5}}
        seen = []

        def fake(method, path, key):
            page = int(path.rsplit("=", 1)[1])
            seen.append(page)
            return pages[page]
        entries = zerobyte.fetch_history(self.job, "key", self.recorded["task"], fake)
        self.assertEqual(seen, [1, 2])
        self.assertEqual([e["id"] for e in entries].count(self.task), 1)
        self.assertTrue(all(e["target"]["scheduleShortId"] == self.job for e in entries))


if __name__ == "__main__":
    unittest.main()
