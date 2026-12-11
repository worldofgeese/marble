#!/usr/bin/env python3
"""Stub-only tests for the host-side marble-upgrade provenance fence.

No podman, ssh, git, network, live pass directory or systemd unit is touched:
the factory read, git calls, image checks, install, restart, mail and record
are replaced with stubs that record their arguments.
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "marble-upgrade.py"
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("marble_upgrade", SCRIPT)
marble_upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(marble_upgrade)

PASS = "ma-9lywc"
COMMIT = "a" * 40
TAG = "localhost/marble:1.5.1-20261128"
PREVIOUS = "localhost/marble:1.4.0-20261127"
STATE = {"tag": TAG, "previous": PREVIOUS, "commit": COMMIT, "what": "tools"}
FACTORY_JSON = f"/srv/marble/passes/{PASS}/factory.json"


class FactoryStateTest(unittest.TestCase):
    def test_reader_uses_factory_helper(self):
        with mock.patch.object(marble_upgrade, "factory", return_value=json.dumps(STATE)) as factory:
            self.assertEqual(marble_upgrade.factory_state(PASS), STATE)
        factory.assert_called_once_with("cat", FACTORY_JSON)

    def test_reader_fails_closed_on_bad_provenance(self):
        bad = ["not json", "[]", json.dumps({}), json.dumps({"tag": TAG, "previous": PREVIOUS}),
               json.dumps({**STATE, "tag": ""}), json.dumps({**STATE, "previous": None}),
               json.dumps({**STATE, "commit": "  "})]
        for payload in bad:
            with self.subTest(payload=payload), mock.patch.object(marble_upgrade, "factory", return_value=payload):
                with self.assertRaises(RuntimeError):
                    marble_upgrade.factory_state(PASS)
        with mock.patch.object(marble_upgrade, "factory", side_effect=RuntimeError("podman failed")):
            with self.assertRaises(RuntimeError):
                marble_upgrade.factory_state(PASS)


class UpgradeFenceTest(unittest.TestCase):
    def run_main(self, *, state=None, commit=COMMIT, bundle=TAG, running=PREVIOUS, pull_error=None):
        state = STATE if state is None else state
        calls = {"factory": [], "git": [], "run": [], "subprocess": []}
        mocks = {name: mock.Mock(return_value=value) for name, value in
                 (("install", None), ("undo", 7), ("restart_healthy", True), ("mail", None), ("record", None))}

        def fake_factory(*args, **kwargs):
            calls["factory"].append(args)
            return json.dumps([{"status": "closed"}]) if args[:2] == ("gc", "bd") else json.dumps(state)

        def fake_git(*args):
            calls["git"].append(args)
            if args[0] == "pull" and pull_error:
                raise RuntimeError(pull_error)
            if args[0] in ("log", "rev-list"):
                return commit
            return ""

        def fake_run(*args, **kwargs):
            calls["run"].append(args)
            return ""

        def fake_subprocess_run(args, **kwargs):
            calls["subprocess"].append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(marble_upgrade, "factory", side_effect=fake_factory), \
             mock.patch.object(marble_upgrade, "git", side_effect=fake_git), \
             mock.patch.object(marble_upgrade, "run", side_effect=fake_run), \
             mock.patch.object(marble_upgrade.subprocess, "run", side_effect=fake_subprocess_run), \
             mock.patch.object(marble_upgrade, "bundle_image", return_value=bundle), \
             mock.patch.object(marble_upgrade, "running_image", return_value=running), \
             mock.patch.object(marble_upgrade, "install", mocks["install"]), \
             mock.patch.object(marble_upgrade, "undo", mocks["undo"]), \
             mock.patch.object(marble_upgrade, "restart_healthy", mocks["restart_healthy"]), \
             mock.patch.object(marble_upgrade, "mail", mocks["mail"]), \
             mock.patch.object(marble_upgrade, "record", mocks["record"]):
            result = marble_upgrade.main(PASS)
        return result, calls, mocks

    def assert_fenced(self, result, mocks):
        self.assertNotEqual(result, 0)
        mocks["install"].assert_not_called()
        mocks["undo"].assert_not_called()
        mocks["restart_healthy"].assert_not_called()
        mocks["mail"].assert_not_called()
        mocks["record"].assert_not_called()

    def test_valid_provenance_installs_without_deleting_images(self):
        result, calls, mocks = self.run_main()
        self.assertEqual(result, 0)
        mocks["install"].assert_called_once_with()
        mocks["undo"].assert_not_called()
        mocks["restart_healthy"].assert_called_once_with(TAG)
        mocks["record"].assert_called_once_with(PASS, "upgraded")
        self.assertIn(("cat", FACTORY_JSON), calls["factory"])
        for call in calls["run"] + calls["subprocess"]:
            self.assertFalse(any("rmi" in str(arg) or "{{.Repository}}" in str(arg) for arg in call), call)
        self.assertNotIn("rmi", SCRIPT.read_text())

    def test_commit_mismatch_fails_closed(self):
        result, _, mocks = self.run_main(commit="b" * 40)
        self.assert_fenced(result, mocks)

    def test_tag_mismatch_fails_closed(self):
        result, _, mocks = self.run_main(bundle="localhost/marble:other")
        self.assert_fenced(result, mocks)

    def test_previous_mismatch_fails_closed(self):
        result, _, mocks = self.run_main(running="localhost/marble:other")
        self.assert_fenced(result, mocks)

    def test_missing_provenance_fails_closed(self):
        state = {k: v for k, v in STATE.items() if k != "commit"}
        result, _, mocks = self.run_main(state=state)
        self.assert_fenced(result, mocks)

    def test_failed_beads_migration_triggers_undo(self):
        with mock.patch.object(marble_upgrade, "migrate_beads_stores", return_value="schema skew"):
            result, _, mocks = self.run_main()
        self.assertEqual(result, 7)
        mocks["undo"].assert_called_once()
        self.assertIn("schema skew", mocks["undo"].call_args[0][4])
        mocks["record"].assert_not_called()

    def test_failed_pull_fails_closed(self):
        result, calls, mocks = self.run_main(pull_error="diverged")
        self.assertIn(("pull", "-q", "--ff-only"), calls["git"])
        self.assert_fenced(result, mocks)


if __name__ == "__main__":
    unittest.main()
