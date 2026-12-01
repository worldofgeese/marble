#!/usr/bin/env python3
"""loving-kypris's containers outside Quadlet and /boot usage in the survey and
the Report (bead home-manager-832c.11.21.1). The container rows are the shape
`podman ps -a --format json` printed on loving-kypris on 2026-12-01; nothing
touches a host or the network.
"""
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("survey_kypris", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)
rspec = importlib.util.spec_from_file_location("report_kypris", STEPS / "report.py")
report = importlib.util.module_from_spec(rspec)
rspec.loader.exec_module(report)

NOW = 1_764_590_400  # 2025-12-01T12:00:00Z
DAY = 86400
CONTAINERS = [
    {"Names": ["nogon"], "State": "running", "Image": "localhost/nogon:latest",
     "Created": NOW - 30 * DAY,
     "Labels": {"PODMAN_SYSTEMD_UNIT": "nogon.service", "io.containers.autoupdate": "registry"}},
    {"Names": ["trusting_borg"], "State": "running", "Image": "docker.io/library/alpine:latest",
     "Created": NOW - 14 * DAY, "Labels": None},
    {"Names": ["eager_hopper"], "State": "exited", "Image": "quay.io/fedora/fedora:41",
     "Created": NOW - 5 * DAY, "Labels": {"maintainer": "x"}},
    {"Names": ["fresh_one_off"], "State": "exited", "Image": "docker.io/library/alpine:latest",
     "Created": NOW - 3600, "Labels": {}},
]
BOOT_DF = ("Filesystem     1024-blocks   Used Available Capacity Mounted on\n"
           "/dev/nvme0n1p3      358271 297364    36487      83% /boot\n")


def tar_of(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Unmanaged(unittest.TestCase):
    def test_fake_unlabeled_container_is_reported(self):
        found = survey.kypris.unmanaged(CONTAINERS, NOW)
        self.assertEqual([c["name"] for c in found], ["trusting_borg", "eager_hopper"])
        self.assertEqual(found[0]["age_days"], 14)

    def test_capture_asks_for_boot(self):
        self.assertIn("df -P -k /boot", survey.CAPTURE)


class Survey(unittest.TestCase):
    def test_capture_to_report(self):
        stdout = tar_of({"containers.json": json.dumps(CONTAINERS), "boot.df": BOOT_DF,
                         **{f"{c['Names'][0]}.log": "ok\n" for c in CONTAINERS}})
        proc = subprocess.CompletedProcess([], 0, stdout, b"")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(survey, "host", return_value=proc), \
                mock.patch.object(survey, "PASS_DIR", Path(d)):
            logs = Path(d) / "survey" / "logs"
            containers, _ = survey.capture(logs)
            data = survey.write_host(survey.kypris.survey_host(logs, containers, NOW))
            self.assertEqual(json.loads((Path(d) / "survey" / "host.json").read_text()), data)
            out = report.host_lines(d)
        text = "\n".join(out)
        self.assertEqual(out[0], "loving-kypris, read only:")
        self.assertIn("Containers outside Quadlet (no PODMAN_SYSTEMD_UNIT label) older than "
                      "2 days: 2 (1 running): trusting_borg running 14 days; "
                      "eager_hopper exited 5 days. Report only; nothing was removed.", text)
        self.assertIn("/boot: 83% used (35.6 MiB free), at or above 75%", text)
        self.assertEqual(len(survey.kypris.warnings(data)), 2)

    def test_quiet_host(self):
        data = {"unmanaged_days": 2, "unmanaged": [],
                "boot": {"used_pct": 43, "avail_kb": 190724}}
        self.assertEqual(survey.kypris.lines(data), [
            "loving-kypris, read only:",
            "- Containers outside Quadlet (no PODMAN_SYSTEMD_UNIT label) older than 2 days: 0.",
            "- /boot: 43% used (186.3 MiB free)."])
        self.assertEqual(survey.kypris.warnings(data), [])

    def test_missing_record_and_missing_df(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(report.host_lines(d), ["loving-kypris: not surveyed this pass."])
            data = survey.kypris.survey_host(Path(d), [], NOW)
        self.assertIsNone(data["boot"])
        self.assertIn("- /boot: not read this pass.", survey.kypris.lines(data))


if __name__ == "__main__":
    unittest.main()
