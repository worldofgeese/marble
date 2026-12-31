#!/usr/bin/env python3
"""Tests for tdarr-original-language.py: the remote command, a good run is
silent, one mail per failure episode after two failed runs in a row, the
silent all-clear after two good runs, ssh/timeout/missing-script failures, a
mail that cannot go, the state file and --dry-run. Fake `ssh` and `gc`
commands on PATH stand in for mother and the mailbox. The tests write only
inside their temporary directories.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city
spec = importlib.util.spec_from_file_location("tdarr_original_language",
                                              ASSETS / "tdarr-original-language.py")
lang = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lang)
NOW = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.mails = self.root / "mails.jsonl"
        self.fake("ssh", "#!/bin/sh\n"
                         "host=$5\n"  # ssh -o BatchMode=yes -o ConnectTimeout=10 <host> <cmd>
                         f"d='{self.root}'\n"
                         "printf '%s' \"$6\" > \"$d/$host.cmd\"\n"
                         "cat \"$d/$host.out\"\n"
                         "cat \"$d/$host.err\" >&2\n"
                         "exit $(cat \"$d/$host.rc\")\n")
        self.good_gc()
        self.mother("build-lookup: wrote 760 entries to " + lang.LOOKUP + "\n")
        self.state = self.root / "state" / "tdarr-original-language.json"
        for p in (patch.object(lang, "STATE", self.state),
                  patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"})):
            p.start()
            self.addCleanup(p.stop)

    def good_gc(self):
        self.fake("gc", "#!/usr/bin/env python3\n"
                        "import json, sys\n"
                        f"log = '{self.mails}'\n"
                        "argv = sys.argv[1:]\n"
                        "key = argv[argv.index('--dedup') + 1]\n"
                        "seen = [json.loads(l)['key'] for l in open(log)] "
                        "if __import__('os').path.exists(log) else []\n"
                        "open(log, 'a').write(json.dumps({'argv': argv, 'key': key}) + '\\n')\n"
                        "print(json.dumps({'ok': True, 'already_done': key in seen}))\n")

    def bad_gc(self):
        self.fake("gc", "#!/bin/sh\necho 'gc: mail store busy' >&2\nexit 1\n")

    def fake(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o755)

    def mother(self, out="", rc=0, err=""):
        (self.root / "mother.out").write_text(out)
        (self.root / "mother.err").write_text(err)
        (self.root / "mother.rc").write_text(str(rc))

    def failing(self):
        self.mother(rc=1, err="build-lookup: radarr /api/v3/movie: HTTP 503")

    def run_main(self, at=NOW, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = lang.main(list(args), now=at)
        return rc, out.getvalue(), err.getvalue()

    def sent(self):
        if not self.mails.exists():
            return []
        return [json.loads(line) for line in self.mails.read_text().splitlines()]

    def subject(self, mail):
        return mail["argv"][mail["argv"].index("-s") + 1]


class OrderTests(unittest.TestCase):
    def test_order_is_hourly_with_120_s(self):
        order = tomllib.loads((CITY / "orders" / "tdarr-original-language.toml")
                              .read_text())["order"]
        self.assertEqual((order["trigger"], order["interval"], order["timeout"], order["exec"]),
                         ("cooldown", "1h", "120s", "assets/tdarr-original-language.py"))
        self.assertEqual(lang.ORDER_TIMEOUT, 120)
        self.assertTrue(os.access(ASSETS / "tdarr-original-language.py", os.X_OK))


class RunTests(Base):
    def test_remote_command_runs_the_installed_script(self):
        self.run_main()
        cmd = (self.root / "mother.cmd").read_text()
        self.assertTrue(cmd.startswith("timeout --kill-after="))
        self.assertIn("cd /volume1/homes/taohansen/docker", cmd)
        self.assertIn("python3 -B tdarr/original-language/build-lookup.py &&", cmd)
        self.assertIn("exec python3 -B tdarr/policy/title_policy.py", cmd)
        self.assertIn("--overrides tdarr/policy/title-overrides.json", cmd)
        self.assertIn("--output /volume1/video/.tdarr/title-policy.json", cmd)
        self.assertNotIn("--dry-run", cmd)

    def test_dry_run_applies_to_both_lookups(self):
        cmd = lang.remote_script(True)
        self.assertEqual(cmd.count("--dry-run"), 2)

    def test_good_run_is_silent(self):
        rc, out, err = self.run_main()
        self.assertEqual((rc, out, err), (0, "", ""))
        self.assertEqual(self.sent(), [])
        self.assertEqual(json.loads(self.state.read_text()), {})

    def test_one_failure_does_not_mail_and_recovery_forgets_it(self):
        self.failing()
        rc, out, err = self.run_main()
        self.assertEqual(rc, 0)
        self.assertIn("HTTP 503", err)
        self.assertEqual(self.sent(), [])
        self.assertEqual(json.loads(self.state.read_text())["episode"]["bad"], 1)
        self.mother()
        self.run_main(NOW + HOUR)
        self.assertEqual(json.loads(self.state.read_text()), {})
        self.assertEqual(self.sent(), [])

    def test_episode_mails_once_then_clears_silently(self):
        self.failing()
        self.run_main()
        rc, out, err = self.run_main(NOW + HOUR)
        self.assertEqual(rc, 0)
        self.assertIn("mailed Tao", out)
        mails = self.sent()
        self.assertEqual(len(mails), 1)
        self.assertEqual(mails[0]["key"], f"tdarr-lookup-{int(NOW.timestamp())}")
        self.assertIn("original-language lookup is not refreshing", self.subject(mails[0]))
        text = mails[0]["argv"][mails[0]["argv"].index("-m") + 1]
        self.assertIn("radarr /api/v3/movie: HTTP 503", text)
        for i in range(2, 5):  # still failing: no new mail
            self.run_main(NOW + i * HOUR)
        self.assertEqual(len(self.sent()), 1)
        self.mother()
        self.run_main(NOW + 5 * HOUR)
        self.assertEqual(len(self.sent()), 1)  # one good run is not enough
        self.run_main(NOW + 6 * HOUR)
        mails = self.sent()
        self.assertEqual(len(mails), 1)
        [file] = (self.state.parent / "attention").glob("*.jsonl")
        row = json.loads(file.read_text())
        self.assertEqual(row["kind"], "tdarr-recovery")
        self.assertEqual(row["key"], f"tdarr-lookup-{int(NOW.timestamp())}-clear")
        self.assertEqual(json.loads(self.state.read_text()), {})

    def test_failure_kinds(self):
        cases = [
            (124, "", "ran out of time on mother"),
            (255, "ssh: connect to host mother port 2235: Connection refused",
             "ssh mother failed: ssh: connect to host"),
            (lang.MISSING, "/volume1/homes/taohansen/docker/tdarr/original-language/"
             "build-lookup.py is not on mother", "build-lookup.py is not on mother"),
            (1, "build-lookup: the lookup would shrink from 760 to 10 entries",
             "build-lookup.py exited 1: build-lookup: the lookup would shrink"),
        ]
        for rc, err, want in cases:
            with self.subTest(rc=rc):
                self.mother(rc=rc, err=err)
                self.assertIn(want, lang.refresh(False))

    def test_ssh_timeout(self):
        self.fake("ssh", "#!/bin/sh\nexec sleep 5\n")
        with patch.object(lang, "SSH_CAP", 11), patch.object(lang, "budget", lambda t: 0.5):
            self.assertIn("no answer within", lang.refresh(False))

    def test_mail_failure_retries_next_run(self):
        self.failing()
        self.bad_gc()
        self.run_main()
        rc, out, err = self.run_main(NOW + HOUR)
        self.assertEqual(rc, 1)
        self.assertIn("cannot mail", err)
        self.assertFalse(json.loads(self.state.read_text())["episode"]["alerted"])
        self.good_gc()
        self.run_main(NOW + 2 * HOUR)
        self.assertEqual(len(self.sent()), 1)

    def test_bad_state_is_reset(self):
        self.state.parent.mkdir(parents=True)
        for text in ("{not json", '{"episode": {"since": "never"}}', "[]"):
            with self.subTest(text=text):
                self.state.write_text(text)
                rc, out, err = self.run_main()
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(self.state.read_text()), {})

    def test_dry_run_passes_dry_run_and_saves_nothing(self):
        self.failing()
        self.run_main(NOW, "--dry-run")
        self.assertIn("build-lookup.py --dry-run", (self.root / "mother.cmd").read_text())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    unittest.main()
