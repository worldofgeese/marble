#!/usr/bin/env python3
"""marble_core/adapters/files.py: a write replaces the whole file or nothing,
keeps the old mode, and leaves no temporary file when it fails."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
sys.dont_write_bytecode = True
from marble_core.adapters import files  # noqa: E402


class WriteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
    def test_json_is_sorted_with_a_final_newline_and_folders_are_made(self):
        path = self.dir / "a" / "b.json"
        files.write_json(path, {"b": 1, "a": 2})
        self.assertEqual(path.read_text(), '{\n "a": 2,\n "b": 1\n}\n')
    def test_the_old_mode_is_kept(self):
        path = self.dir / "secret.json"
        path.write_text("{}")
        path.chmod(0o600)
        files.write_json(path, {"x": 1})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), {"x": 1})
    def test_a_failed_write_keeps_the_old_file_and_leaves_no_temporary(self):
        path = self.dir / "state.json"
        path.write_text('{"old": true}\n')
        with mock.patch.object(files.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                files.write_json(path, {"new": True})
        self.assertEqual(path.read_text(), '{"old": true}\n')
        self.assertEqual(sorted(os.listdir(self.dir)), ["state.json"])
    def test_data_that_is_not_json_raises_before_anything_is_written(self):
        path = self.dir / "state.json"
        with self.assertRaises(TypeError):
            files.write_json(path, {"x": object()})
        self.assertEqual(os.listdir(self.dir), [])


class ReadJson(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
    def test_a_missing_file_is_the_default_and_no_problem(self):
        self.assertEqual(files.read_json(self.dir / "x.json"), ({}, None))
        self.assertEqual(files.read_json(self.dir / "x.json", []), ([], None))
    def test_a_good_file_is_read_whatever_its_shape(self):
        (self.dir / "x.json").write_text("[1087]")
        self.assertEqual(files.read_json(self.dir / "x.json"), ([1087], None))
    def test_a_corrupt_file_is_kept_as_bad_and_named(self):
        path = self.dir / "x.json"
        path.write_text("{\"cursor\": ")
        data, problem = files.read_json(path)
        self.assertEqual(data, {})
        self.assertIn("is not JSON", problem)
        self.assertIn("kept as x.json.bad", problem)
        self.assertFalse(path.exists())
        self.assertEqual((self.dir / "x.json.bad").read_text(), "{\"cursor\": ")
    def test_a_write_is_flushed_to_disk(self):
        with mock.patch.object(files.os, "fsync", wraps=os.fsync) as fsync:
            files.write_json(self.dir / "x.json", {"a": 1})
        fsync.assert_called_once()
if __name__ == "__main__":
    unittest.main()
