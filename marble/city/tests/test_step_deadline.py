#!/usr/bin/env python3
"""Tests for the step deadline (home-manager-832c.5.8).

run-step.py kills a step's whole process group at STEP_TIMEOUT, and every
subprocess.run inside a step gets at most what is left of MARBLE_STEP_DEADLINE,
so no inner call outlives the step and no ssh child survives the kill.
"""
import ast
import importlib.util
import os
import subprocess
import sys
import shutil
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("run_step_deadline", ASSETS / "run-step.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

BUDGET = runner.STEP_TIMEOUT - runner.STEP_MARGIN


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie is dead for our purposes; only a reaped or running pid matters.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def literal_timeouts(path):
    """(line, seconds) for every timeout=<number> keyword in a step script."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.keyword) and node.arg == "timeout" \
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, (int, float)):
            found.append((node.value.lineno, node.value.value))
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, (int, float)) and any(
                    isinstance(t, ast.Name) and t.id.endswith("TIMEOUT") for t in node.targets):
            found.append((node.lineno, node.value.value))
    return found


class StepTimeoutTable(unittest.TestCase):
    def test_every_declared_timeout_fits_the_step_budget(self):
        """No single call in a step asks for more than the step may run. Their
        sum can, which is why _common.budget cuts each one to the time left."""
        for path in sorted(STEPS.glob("*.py")):
            for line, seconds in literal_timeouts(path):
                with self.subTest(step=path.name, line=line):
                    self.assertLess(seconds, BUDGET)

    def test_budget_leaves_the_step_time_to_report(self):
        self.assertGreater(runner.STEP_MARGIN, runner.KILL_GRACE)
        self.assertLess(runner.STEP_TIMEOUT + 2 * runner.KILL_GRACE, 300)  # gc's 5 minutes


class BudgetTest(unittest.TestCase):
    def run_py(self, code, deadline_in):
        env = dict(os.environ, MARBLE_STEP_DEADLINE=f"{time.time() + deadline_in:.3f}",
                   PYTHONPATH=str(STEPS), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_inner_timeout_is_cut_to_the_deadline(self):
        start = time.time()
        proc = self.run_py("""
            import subprocess, _common
            try:
                subprocess.run(["sleep", "20"], timeout=200)
            except subprocess.TimeoutExpired as e:
                print(f"cut {e.timeout:.1f}")
            """, deadline_in=1.5)
        self.assertIn("cut ", proc.stdout, proc.stderr)
        self.assertLessEqual(float(proc.stdout.split()[1]), 1.5)
        self.assertLess(time.time() - start, 10)

    def test_host_timeout_is_cut_to_the_deadline(self):
        proc = self.run_py("""
            import _common
            print(_common.budget(180) <= 2, _common.budget(None) <= 2, _common.budget(0.5))
            """, deadline_in=2)
        self.assertEqual(proc.stdout.split(), ["True", "True", "0.5"], proc.stderr)

    def test_past_the_deadline_a_call_fails_at_once(self):
        proc = self.run_py("""
            import subprocess, _common
            try:
                subprocess.run(["sleep", "5"], timeout=60)
            except subprocess.TimeoutExpired:
                print("expired")
            """, deadline_in=-5)
        self.assertEqual(proc.stdout.strip(), "expired", proc.stderr)

    def test_without_a_deadline_nothing_changes(self):
        env = {k: v for k, v in os.environ.items() if k != "MARBLE_STEP_DEADLINE"}
        proc = subprocess.run([sys.executable, "-c", "import subprocess, _common; "
                               "print(subprocess.run is _common._run, _common.budget(180))"],
                              env=dict(env, PYTHONPATH=str(STEPS), PYTHONDONTWRITEBYTECODE="1"),
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.stdout.split(), ["True", "180"], proc.stderr)


class ProcessGroupKillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.pidfile = self.tmp / "child.pid"

    def stub(self, body):
        script = self.tmp / "step.py"
        script.write_text(textwrap.dedent(body))
        return [sys.executable, str(script)]

    def wait_dead(self, pid, seconds=5):
        end = time.time() + seconds
        while time.time() < end and alive(pid):
            time.sleep(0.05)
        return not alive(pid)

    def test_a_timed_out_step_leaves_no_child(self):
        """The stub starts a sleeping grandchild (like `ssh host ...`) and hangs."""
        argv = self.stub(f"""
            import subprocess, time
            child = subprocess.Popen(["sleep", "60"])
            open({str(self.pidfile)!r}, "w").write(str(child.pid))
            time.sleep(60)
            """)
        with self.assertRaises(subprocess.TimeoutExpired):
            runner.run_group(argv, 1.5)
        pid = int(self.pidfile.read_text())
        self.assertTrue(self.wait_dead(pid), f"child {pid} survived the step's timeout")

    def test_a_step_that_exits_leaves_no_child(self):
        argv = self.stub(f"""
            import subprocess, json
            child = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open({str(self.pidfile)!r}, "w").write(str(child.pid))
            print(json.dumps({{"outcome": "pass", "summary": "ok"}}))
            """)
        proc = runner.run_group(argv, 20)
        self.assertEqual(proc.returncode, 0)
        self.assertIn('"pass"', proc.stdout)
        pid = int(self.pidfile.read_text())
        self.assertTrue(self.wait_dead(pid), f"child {pid} outlived its step")

    def test_run_reports_a_timeout_as_a_failed_step(self):
        steps = self.tmp / "steps"
        steps.mkdir()
        (steps / "hang.py").write_text("import time\ntime.sleep(60)\n")
        old = (runner.STEPS, runner.START)
        runner.STEPS = steps
        runner.START = time.time() - runner.STEP_TIMEOUT + 1.5  # 1.5 s left
        try:
            result = runner.run("hang", dict(os.environ), self.tmp)
        finally:
            runner.STEPS, runner.START = old
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("timed out", result["summary"])


class RemoteScriptBoundTest(unittest.TestCase):
    """A killed ssh leaves no script running on the host (home-manager-832c.5.8.2).

    A fake ssh runs the command (its last argument) the way the host's forced
    command does (`bash -c "$cmd"`), in a session of its own as sshd would, so
    killing the ssh client does not reach it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        ssh = bindir / "ssh"
        ssh.write_text('#!/usr/bin/env bash\nsetsid bash -c "${@: -1}" &\nwait $!\n')
        ssh.chmod(0o755)
        self.path = f"{bindir}:{os.environ['PATH']}"
        self.pidfile = self.tmp / "remote.pid"

    def step(self, code, deadline_in):
        env = dict(os.environ, MARBLE_STEP_DEADLINE=f"{time.time() + deadline_in:.3f}",
                   PATH=self.path, PYTHONPATH=str(STEPS), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_the_host_script_ends_with_the_step_deadline(self):
        pidfile = str(self.pidfile)
        proc = self.step(f"""
            import subprocess, _common
            try:
                _common.host("sleep 60 & echo $! > {pidfile}; wait", timeout=200)
            except subprocess.TimeoutExpired:
                print("ssh timed out")
            """, deadline_in=1.5)
        self.assertIn("ssh timed out", proc.stdout, proc.stderr)
        pid = int(self.pidfile.read_text())
        self.addCleanup(lambda: alive(pid) and os.kill(pid, 9))
        end = time.time() + 6
        while time.time() < end and alive(pid):
            time.sleep(0.05)
        self.assertFalse(alive(pid), f"host script {pid} outlived the step's ssh")

    def test_exit_status_and_output_pass_through(self):
        proc = self.step("""
            import _common
            p = _common.host('cd ~ && printf "%s %s" "a b" $((6*7)); exit 3', timeout=20)
            print(p.returncode, p.stdout.decode().strip())
            """, deadline_in=20)
        self.assertEqual(proc.stdout.split(), ["3", "a", "b", "42"], proc.stderr)

    def test_the_command_carries_the_budget(self):
        proc = self.step("""
            import shlex, _common
            print(shlex.split(_common.host_command("cd ~ && echo 'a b'", _common.budget(180))))
            print(_common.host_command("true", None))
            """, deadline_in=30)
        first, second = proc.stdout.splitlines()
        self.assertEqual(eval(first), ["timeout", "--kill-after=5", "30", "bash", "-c",
                                       "cd ~ && echo 'a b'"])
        self.assertEqual(second, "true")


if __name__ == "__main__":
    unittest.main()
