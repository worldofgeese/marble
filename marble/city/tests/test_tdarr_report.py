import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ASSETS = Path(__file__).resolve().parents[1] / "assets"
spec = importlib.util.spec_from_file_location("probe", ASSETS / "tdarr-runtime-probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
namespace = {}
exec(probe.REPORT, namespace)
status = namespace["report_status"]


class ReportTests(unittest.TestCase):
    def test_exact_job_source_and_delayed_end(self):
        job = {"_id": "job", "file": "/media/a", "end": 1797343200000,
               "job": {"jobId": "job", "fileId": "file", "footprintId": "foot"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "foot" / "file"
            path.parent.mkdir()
            source = json.dumps({"sourceFile": {"file": job["file"]}})
            path.write_text("job fileVersionLogJSONString:" + source +
                            "\njob 2026-12-15T20:00:00Z Item processing end\n")
            # The report can be written hours after the database end.
            import os
            os.utime(path, (1800000000, 1800000000))
            self.assertEqual(status(tmp, job), "late")
            self.assertEqual(status(tmp, dict(job, file="/media/other")), "mismatch")
            self.assertEqual(status(tmp, dict(job, end=0)), "pending")
            path.write_text("other fileVersionLogJSONString:" + source +
                            "\nother 2026-12-15T20:00:00Z Item processing end\n")
            self.assertEqual(status(tmp, job), "mismatch")
            path.unlink()
            self.assertEqual(status(tmp, job), "missing")


    def test_a_transcode_error_ends_with_the_worker(self):
        job = {"_id": "job", "file": "/media/a", "end": 1797343200000, "status": "Transcode error",
               "job": {"jobId": "job", "fileId": "file", "footprintId": "foot"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "foot" / "file"
            path.parent.mkdir()
            source = json.dumps({"sourceFile": {"file": job["file"]}})
            path.write_text("job fileVersionLogJSONString:" + source + "\n2026-12-15T20:00:00.000Z "
                            "job:Node[InternalNode]:Worker[a]:[Step W10] Worker processing end\n")
            import os
            os.utime(path, (1797343201, 1797343201))
            self.assertEqual(status(tmp, job), "matched")
            # A finished (successful) job still needs the server's end.
            self.assertEqual(status(tmp, dict(job, status="Transcode success")), "mismatch")


if __name__ == "__main__":
    unittest.main()
