#!/usr/bin/env python3
"""Stub-only tests for the factory-upgrade rehearsal shell.

No podman, ssh, network, live volume or gc doctor is touched. A temporary PATH
holds small shell stubs that only log calls and return canned results.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("factory_upgrade", STEPS / "factory-upgrade.py")
factory_upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_upgrade)

REHEARSE = factory_upgrade.REHEARSE

PODMAN = r"""#!/usr/bin/env bash
printf 'podman %s\n' "$*" >> "$STUB_LOG"
case "$1" in
  volume)
    case "$2" in
      rm|create) exit 0 ;;
    esac ;;
  rm|stop) exit 0 ;;
  run)
    if [ "$2" = "--rm" ]; then
      n=0
      [ -f "$STUB_COPY_COUNT" ] && n=$(cat "$STUB_COPY_COUNT")
      n=$((n + 1))
      printf '%s\n' "$n" > "$STUB_COPY_COUNT"
      printf 'copy run %s\n' "$n" >> "$STUB_LOG"
      [ "$n" -le "${STUB_COPY_FAILS:-0}" ] && exit 1
    fi
    exit 0 ;;
  exec)
    case " $* " in
      *' gc doctor --json '*)
        [ -n "${STUB_DOCTOR_SLEEP:-}" ] && sleep "$STUB_DOCTOR_SLEEP"
        printf '{"results":[{"name":"check","status":"ok"}]}\n'
        [ -n "${STUB_DOCTOR_DONE:-}" ] && : > "$STUB_DOCTOR_DONE"
        exit 0 ;;
    esac
    case " $* " in
      *'opencode --help'*) printf 'Usage: opencode --model --session --prompt\n' ;;
    esac
    exit 0 ;;
esac
exit 0
"""

JQ = """#!/usr/bin/env bash
cat >/dev/null
exit 0
"""

RM = r"""#!/usr/bin/env bash
live=0
new=0
for arg in "$@"; do
  case "$arg" in
    */live) live=1 ;;
    */new) new=1 ;;
  esac
done
done_flag=0
if [ -n "${STUB_DOCTOR_DONE:-}" ] && [ -e "$STUB_DOCTOR_DONE" ]; then done_flag=1; fi
printf 'rmtrap live=%s new=%s doctor_done=%s\n' "$live" "$new" "$done_flag" >> "$STUB_LOG"
exec __REAL_RM__ "$@"
""".replace("__REAL_RM__", shutil.which("rm"))


class StubRehearsal(unittest.TestCase):
    """Common stub setup and log helpers."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "stub.log"
        self.log.touch()
        self.copy_count = root / "copy.count"
        self.doctor_done = root / "doctor.done"
        for name, body in (("podman", PODMAN), ("jq", JQ), ("rm", RM)):
            stub = self.bin / name
            stub.write_text(body)
            stub.chmod(0o755)

    def rehearsal(self, copy_fails=0, doctor_sleep=""):
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{env.get('PATH', '')}",
            "STUB_LOG": str(self.log),
            "STUB_COPY_COUNT": str(self.copy_count),
            "STUB_COPY_FAILS": str(copy_fails),
            "STUB_DOCTOR_DONE": str(self.doctor_done),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        if doctor_sleep:
            env["STUB_DOCTOR_SLEEP"] = doctor_sleep
        proc = subprocess.run(
            ["bash", "-c", REHEARSE, "rehearse", "new-image", "old-image"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        return proc, self.log.read_text().splitlines()

    @staticmethod
    def copy_segments(lines):
        runs = [i for i, line in enumerate(lines) if line.startswith("copy run ")]
        segments = []
        start = 0
        for i in runs:
            segments.append(lines[start:i])
            start = i + 1
        return segments

    @staticmethod
    def indexes(segment, prefix):
        return [i for i, line in enumerate(segment) if line.startswith(prefix)]

    def trap_lines(self, lines):
        return [line for line in lines if line.startswith("rmtrap ")]


class RehearsalSyntaxTest(unittest.TestCase):
    def test_generated_shell_is_valid_bash(self):
        result = subprocess.run(["bash", "-n"], input=REHEARSE, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class CopyRetryTest(StubRehearsal):
    def test_third_attempt_succeeds_with_doctor_results_before_cleanup(self):
        proc, lines = self.rehearsal(copy_fails=2)
        segments = self.copy_segments(lines)
        self.assertEqual(len(segments), 3)
        for segment in segments:
            container_rm = self.indexes(segment, "podman rm -f -t 10 ")
            volume_rm = self.indexes(segment, "podman volume rm -f ")
            home_create = self.indexes(segment, "podman volume create marble-rehearsal-home")
            work_create = self.indexes(segment, "podman volume create marble-rehearsal-work")
            self.assertEqual(len(container_rm), 1, segment)
            self.assertEqual(len(volume_rm), 1, segment)
            self.assertEqual(len(home_create), 1, segment)
            self.assertEqual(len(work_create), 1, segment)
            self.assertLess(container_rm[0], home_create[0])
            self.assertLess(volume_rm[0], home_create[0])
            self.assertLess(home_create[0], work_create[0])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok copied the factory's volumes", proc.stdout)
        self.assertIn("ok gc doctor fails no check that passes live", proc.stdout)
        self.assertNotIn("fail ", proc.stdout)
        self.assertIn("copy attempt 1/3 failed", proc.stderr)
        self.assertIn("copy attempt 2/3 failed", proc.stderr)
        traps = self.trap_lines(lines)
        self.assertEqual(len(traps), 1, traps)
        self.assertIn("live=1", traps[0])
        self.assertIn("new=1", traps[0])


class CopyExhaustionTest(StubRehearsal):
    def test_three_failures_wait_for_doctor_before_cleanup(self):
        started = time.monotonic()
        proc, lines = self.rehearsal(copy_fails=3, doctor_sleep="0.4")
        elapsed = time.monotonic() - started
        self.assertEqual(len(self.copy_segments(lines)), 3)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "fail cannot copy the factory's volumes\n")
        self.assertIn("copy attempt 3/3 failed", proc.stderr)
        traps = self.trap_lines(lines)
        self.assertEqual(len(traps), 1, traps)
        self.assertIn("live=1", traps[0])
        self.assertIn("doctor_done=1", traps[0])
        self.assertGreaterEqual(elapsed, 0.35)


if __name__ == "__main__":
    unittest.main()
