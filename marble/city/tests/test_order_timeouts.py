#!/usr/bin/env python3
"""Every script order fits its order's timeout (bead home-manager-832c.11.13).

Gas City kills an exec order at `timeout` and a condition check at
`check_timeout`. The scripts used to give each bd or gc call 90 s under a 120 s
(or 60 s) order, so two slow calls outlived the order and a TimeoutExpired in
close-interrupted left the later passes open. Now each script declares its
order's number (ORDER_TIMEOUT or CHECK_TIMEOUT), pinned here to orders/*.toml,
and its `__main__` calls workflows.deadline() with it, which cuts every inner
call to the time left.
"""
import ast
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import textwrap
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import workflows  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seconds(value):
    value = str(value).strip()
    unit = {"s": 1, "m": 60, "h": 3600}[value[-1]]
    return float(value[:-1]) * unit


def script_orders():
    """(order file, script path, timeout seconds, constant name) for every order
    that runs a script of ours: exec orders and condition checks."""
    found = []
    for path in sorted((CITY / "orders").glob("*.toml")):
        order = tomllib.loads(path.read_text())["order"]
        if order.get("exec"):
            found.append((path.name, CITY / order["exec"], seconds(order["timeout"]),
                          "ORDER_TIMEOUT"))
        if order.get("check"):
            script = next(a for a in shlex.split(order["check"]) if a.endswith(".py"))
            found.append((path.name, CITY / script, seconds(order["check_timeout"]),
                          "CHECK_TIMEOUT"))
    return found


def module_constants(tree):
    return {t.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant) for t in node.targets
            if isinstance(t, ast.Name)}


def main_block(tree):
    for node in tree.body:
        if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test):
            return node
    return None


def literal_timeouts(tree):
    """(line, seconds) for every timeout=<number> and every *_TIMEOUT = <number>."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "timeout" \
                and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, (int, float)):
            found.append((node.value.lineno, node.value.value))
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, (int, float)) and any(
                    isinstance(t, ast.Name) and t.id.endswith("_TIMEOUT")
                    and t.id not in ("ORDER_TIMEOUT", "CHECK_TIMEOUT") for t in node.targets):
            found.append((node.lineno, node.value.value))
    return found


class OrderTable(unittest.TestCase):
    def test_the_table_covers_every_script_order(self):
        names = {(o, p.name) for o, p, _, _ in script_orders()}
        for want in [("close-interrupted.toml", "close-interrupted.py"),
                     ("stall-watch.toml", "stall-watch.py"),
                     ("telegram-relay.toml", "telegram-relay.py"),
                     ("suspension-watch.toml", "suspension-watch.py"),
                     ("nudge-marker-sweep.toml", "nudge-marker-sweep.py"),
                     ("tmux-server-keepalive.toml", "tmux-server-keepalive.py"),
                     ("pre-update-pass.toml", "order-check.py"),
                     ("post-update-pass.toml", "order-check.py"),
                     ("marble-request.toml", "order-check.py"),
                     ("model-rank.toml", "model_rank.py")]:
            self.assertIn(want, names)

    def test_each_script_declares_its_orders_timeout(self):
        for order, script, limit, name in script_orders():
            with self.subTest(order=order):
                constants = module_constants(ast.parse(script.read_text()))
                self.assertEqual(constants.get(name), limit,
                                 f"{script.name} {name} must equal {order}'s {limit:g} s")

    def test_each_script_sets_the_deadline_in_main_only(self):
        for order, script, _limit, name in script_orders():
            with self.subTest(order=order):
                tree = ast.parse(script.read_text())
                block = main_block(tree)
                self.assertIsNotNone(block, f"{script.name} has no __main__ block")
                calls = [n for n in ast.walk(block) if isinstance(n, ast.Call)
                         and ast.unparse(n.func).endswith("deadline")]
                self.assertTrue(calls, f"{script.name} __main__ never calls deadline()")
                self.assertEqual(ast.unparse(calls[0].args[0]), name)
                # Never in main(): a test that calls main() must not bound the suite.
                body = [n for n in tree.body if not (isinstance(n, ast.If) and n is block)]
                self.assertFalse([n for top in body for n in ast.walk(top)
                                  if isinstance(n, ast.Call)
                                  and ast.unparse(n.func) == "deadline"])

    def test_no_single_call_asks_for_more_than_the_order_leaves(self):
        for order, script, limit, _name in script_orders():
            for line, value in literal_timeouts(ast.parse(script.read_text())):
                with self.subTest(order=order, line=line):
                    self.assertLessEqual(value, limit - workflows.DEADLINE_MARGIN)

    def test_the_deadline_leaves_room_to_report(self):
        for order, _script, limit, _name in script_orders():
            with self.subTest(order=order):
                self.assertGreater(limit - workflows.DEADLINE_MARGIN, limit / 2)


class Deadline(unittest.TestCase):
    def run_py(self, code):
        env = dict(os.environ, PYTHONPATH=str(ASSETS), PYTHONDONTWRITEBYTECODE="1")
        env.pop("MARBLE_STEP_DEADLINE", None)
        return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_two_90_s_calls_cannot_outlive_a_3_s_order(self):
        start = time.monotonic()
        proc = self.run_py("""
            import subprocess, workflows
            workflows.deadline(3, margin=1)
            for _ in range(2):
                try:
                    workflows.run("sleep", "20")          # 90 s by default
                except subprocess.TimeoutExpired:
                    pass
            try:
                subprocess.run(["sleep", "20"], timeout=90)  # a bare call, too
            except subprocess.TimeoutExpired:
                print("bounded")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bounded", proc.stdout)
        self.assertLess(time.monotonic() - start, 8)

    def test_the_deadline_reaches_a_step_module_it_loads(self):
        proc = self.run_py("""
            import os, time, workflows
            workflows.deadline(30, margin=10)
            left = float(os.environ["MARBLE_STEP_DEADLINE"]) - time.time()
            print(round(left))
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertAlmostEqual(int(proc.stdout), 20, delta=2)

    def test_without_a_deadline_nothing_is_cut(self):
        with mock.patch.object(workflows, "DEADLINE", None):
            self.assertEqual(workflows.budget(90), 90)


class CloseInterrupted(unittest.TestCase):
    def setUp(self):
        self.ci = load("close_interrupted_test", ASSETS / "close-interrupted.py")

    def test_one_timing_out_workflow_does_not_leave_the_others_open(self):
        listed = [({"id": f"ma-{n}"}, "pre-update-pass") for n in (1, 2, 3)]
        deleted = []

        def run(*args, timeout=None):
            if args[:3] == ("gc", "convoy", "delete"):
                if args[3] == "ma-2":
                    raise subprocess.TimeoutExpired(list(args), timeout)
                deleted.append(args[3])
            return ""
        err = io.StringIO()
        with mock.patch.object(self.ci, "workflows", lambda: iter(listed)), \
                mock.patch.object(self.ci, "run", run), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = self.ci.main()
        self.assertEqual(deleted, ["ma-1", "ma-3"])
        self.assertEqual(code, 1)
        self.assertIn("ma-2: no answer within", err.getvalue())

    def test_a_failing_bd_call_is_also_only_its_own_workflow(self):
        listed = [({"id": f"ma-{n}"}, "marble-request") for n in (1, 2)]
        deleted = []

        def run(*args, timeout=None):
            if args[:2] == ("bd", "update") and args[2] == "ma-1":
                raise OSError("bd is gone")
            if args[:3] == ("gc", "convoy", "delete"):
                deleted.append(args[3])
            return ""
        with mock.patch.object(self.ci, "workflows", lambda: iter(listed)), \
                mock.patch.object(self.ci, "run", run), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.ci.main(), 1)
        self.assertEqual(deleted, ["ma-2"])

    def test_a_call_asks_for_its_own_bound_not_the_default_90_s(self):
        timeouts = []

        def run(*args, timeout=None):
            timeouts.append(timeout)
            return ""
        with mock.patch.object(self.ci, "workflows", lambda: iter([({"id": "ma-1"}, "x")])), \
                mock.patch.object(self.ci, "run", run), redirect_stdout(io.StringIO()):
            self.ci.main()
        self.assertEqual(timeouts, [self.ci.CALL_TIMEOUT] * 2)
        self.assertLess(2 * self.ci.CALL_TIMEOUT, self.ci.ORDER_TIMEOUT)


class OrderCheckHistory(unittest.TestCase):
    def setUp(self):
        self.oc = load("order_check_history_test", ASSETS / "order-check.py")

    def test_ten_thousand_history_beads_and_the_query_is_bounded(self):
        moment = datetime(2026, 12, 1, 22, 1, tzinfo=timezone.utc)
        old = [{"id": f"ma-{n}", "status": "closed", "created_at": "2026-01-01T22:05:00Z",
                "metadata": {"gc.kind": "workflow", "gc.formula_name": "pre-update-pass"}}
               for n in range(10_000)]
        calls = []

        def run(*args, timeout=None):
            calls.append(args)
            if "--all" not in args:
                return "[]"  # nothing open
            if "--created-after" in args:  # bd filters: none of the old roots is recent
                return "[]"
            return json.dumps(old)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment
        start = time.monotonic()
        with mock.patch.object(workflows, "run", run), \
                mock.patch.object(self.oc, "datetime", Clock), redirect_stdout(io.StringIO()):
            code = self.oc.main(["pass", "pre-update-pass", "22:00", "23:00"])
        self.assertLess(time.monotonic() - start, 60)
        self.assertEqual(code, 0)  # due: no pre-update-pass started since 22:00
        history = [a for a in calls if "--all" in a]
        self.assertEqual(len(history), 1)
        after = history[0][history[0].index("--created-after") + 1]
        self.assertEqual(after, "2026-11-30T22:01:00Z")

    def test_a_pass_started_today_still_counts(self):
        moment = datetime(2026, 12, 1, 22, 30, tzinfo=timezone.utc)
        today = [{"id": "ma-1", "status": "closed", "created_at": "2026-12-01T22:02:00Z",
                  "metadata": {"gc.kind": "workflow", "gc.formula_name": "pre-update-pass"}}]

        def run(*args, timeout=None):
            return json.dumps(today) if "--all" in args else "[]"

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment
        with mock.patch.object(workflows, "run", run), \
                mock.patch.object(self.oc, "datetime", Clock), redirect_stdout(io.StringIO()):
            self.assertEqual(self.oc.main(["pass", "pre-update-pass", "22:00", "23:00"]), 1)


class TelegramRelay(unittest.TestCase):
    def setUp(self):
        self.relay = load("telegram_relay_test", ASSETS / "telegram-relay.py")
        self.mail = [{"id": "gm-1", "subject": "hello", "body": "world", "read": False}]
        token = Path(self.id().replace(".", "_"))
        self.token = Path(os.environ.get("TMPDIR", "/tmp")) / f"{token}.token"
        self.token.write_text("not-a-real-token\n")
        self.addCleanup(self.token.unlink)
        self.calls = []

    def run_relay(self, gc_fail=(), send=lambda *a: True):
        calls, sent = self.calls, []

        def gc(*args):
            calls.append(args)
            if args[:2] == ("mail", "inbox"):
                return json.dumps(self.mail)
            if args[1] in gc_fail:
                raise subprocess.CalledProcessError(1, ["gc", *args], stderr="store busy")
            return ""

        def fake_send(token, text, silent):
            sent.append(text)
            return send(token, text, silent)
        err = io.StringIO()
        with mock.patch.object(self.relay, "gc", gc), \
                mock.patch.object(self.relay, "send", fake_send), \
                mock.patch.object(self.relay, "TOKEN_FILE", str(self.token)), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = self.relay.main()
        return code, calls, sent, err.getvalue()

    def test_a_mark_read_failure_sends_nothing(self):
        code, _calls, sent, err = self.run_relay(gc_fail=("mark-read",))
        self.assertEqual(sent, [])
        self.assertEqual(code, 1)
        self.assertIn("cannot be marked read", err)

    def test_the_mail_is_marked_read_before_it_is_sent(self):
        seen = []
        code, calls, sent, _ = self.run_relay(send=lambda *a: seen.append(list(self.calls)) or True)
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn(("mail", "mark-read", "gm-1"), seen[0])  # before the send
        self.assertNotIn(("mail", "mark-unread", "gm-1"), calls)

    def test_a_refused_send_puts_the_mail_back(self):
        code, calls, sent, err = self.run_relay(send=lambda *a: False)
        self.assertEqual(len(sent), 1)
        self.assertEqual(calls[-1], ("mail", "mark-unread", "gm-1"))
        self.assertEqual(code, 1)
        self.assertIn("waits for the next run", err)

    def test_a_send_that_times_out_puts_the_mail_back(self):
        def timeout(*a):
            raise TimeoutError("timed out")
        code, calls, _sent, _err = self.run_relay(send=timeout)
        self.assertEqual(calls[-1], ("mail", "mark-unread", "gm-1"))
        self.assertEqual(code, 1)

    def test_every_gc_call_is_bounded(self):
        src = (ASSETS / "telegram-relay.py").read_text()
        tree = ast.parse(src)
        gc = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "gc")
        self.assertIn("timeout=budget(GC_TIMEOUT)", ast.unparse(gc))


if __name__ == "__main__":
    unittest.main()
