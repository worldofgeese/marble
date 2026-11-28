#!/usr/bin/env python3
"""Stub-only tests for factory-packs.py.

No network, native gc, git or deploy call runs: upstream reads, import upgrade
and git calls are replaced with stubs that record their arguments.
"""
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
REPO = CITY.parent.parent
STEPS = CITY / "assets" / "steps"
FORMULA = CITY / "formulas" / "maintenance-pass.toml"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("factory_packs", STEPS / "factory-packs.py")
factory_packs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_packs)

OLD_GC = "1" * 40
OLD_PACKS = "2" * 40
NEW_GC = "a" * 40
NEW_PACKS = "b" * 40


class StubbedDone(Exception):
    """Stop main() when done() would exit, keeping the emitted call."""

    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata


def make_clone(root, gc_sha=OLD_GC, packs_sha=OLD_PACKS):
    """Copy the tracked city files into a scratch clone with known pins."""
    clone = root / "clone"
    for rel, pins in factory_packs.PINS.items():
        lines = (REPO / rel).read_text().splitlines(keepends=True)
        for lineno, name in pins:
            body = lines[lineno - 1].rstrip("\r\n")
            assert re.fullmatch(r'version = "sha:[0-9a-f]{40}"', body), (rel, lineno)
            sha = gc_sha if name == "gascity" else packs_sha
            lines[lineno - 1] = f'version = "sha:{sha}"' + lines[lineno - 1][len(body):]
        path = clone / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(lines))
    (clone / "marble/city/packs.lock").write_text(f"schema = 1\n# {gc_sha} {packs_sha}\n")
    return clone


class StepCase(unittest.TestCase):
    """Common scratch clone and done() stub."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clone = make_clone(self.root)
        self.results = []
        for patch in (
            mock.patch.object(factory_packs, "CLONE", self.clone),
            mock.patch.object(factory_packs, "GC", self.root / "not-a-real-gc"),
            mock.patch.object(factory_packs, "done", side_effect=self.record_done),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def record_done(self, outcome, summary, metadata=None, root_metadata=None):
        self.results.append((outcome, summary, metadata or {}))
        raise StubbedDone(outcome, summary, metadata or {})

    def run_step(self, kind="pre-update", gc_sha=NEW_GC, packs_sha=NEW_PACKS):
        self.import_calls = []
        self.git_calls = []
        self.head_calls = []

        def upstream(repo):
            self.head_calls.append(repo)
            return gc_sha if repo == factory_packs.SOURCES["gascity"] else packs_sha

        def upgrade(city):
            self.import_calls.append(city)
            (self.clone / "marble/city/packs.lock").write_text(
                f"schema = 1\n# {gc_sha} {packs_sha}\n")

        def git(clone, *args):
            self.git_calls.append((clone, args))
            return "cafebabe1234" if args and args[0] == "rev-parse" else ""

        with mock.patch.dict(os.environ, {"GC_SCRIPT_BEAD_METADATA_MARBLE_KIND": kind}), \
                mock.patch.object(factory_packs, "upstream_head", side_effect=upstream), \
                mock.patch.object(factory_packs, "import_upgrade", side_effect=upgrade), \
                mock.patch.object(factory_packs, "git", side_effect=git):
            try:
                factory_packs.main()
            except StubbedDone as e:
                return e
        self.fail("main() did not call done()")

    def snapshot(self):
        return {rel: (self.clone / rel).read_text() for rel in (*factory_packs.PINS, "marble/city/packs.lock")}


class RewriteTest(StepCase):
    def test_pre_update_rewrites_exact_five_version_lines(self):
        before = {rel: text.splitlines(keepends=True) for rel, text in self.snapshot().items()}
        result = self.run_step()
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.metadata["marble.result"], "applied")
        self.assertEqual(result.metadata["marble.gascity_sha"], NEW_GC)
        self.assertEqual(result.metadata["marble.gascity_packs_sha"], NEW_PACKS)

        changed = []
        for rel, pins in factory_packs.PINS.items():
            after = (self.clone / rel).read_text().splitlines(keepends=True)
            self.assertEqual(len(after), len(before[rel]))
            for lineno, (old, new) in enumerate(zip(before[rel], after), 1):
                if old == new:
                    self.assertNotIn(lineno, [n for n, _ in pins], (rel, lineno))
                    continue
                changed.append((rel, lineno))
                self.assertIn(lineno, [n for n, _ in pins])
                name = dict(pins)[lineno]
                sha = NEW_GC if name == "gascity" else NEW_PACKS
                self.assertEqual(new, f'version = "sha:{sha}"' + old[len(old.rstrip("\r\n")):])
        self.assertEqual(len(changed), 5)
        self.assertIn(NEW_GC, (self.clone / "marble/city/packs.lock").read_text())
        self.assertIn(NEW_PACKS, (self.clone / "marble/city/packs.lock").read_text())


class NoChangeTest(StepCase):
    def test_no_op_when_already_current(self):
        self.clone = make_clone(self.root, NEW_GC, NEW_PACKS)
        before = self.snapshot()
        result = self.run_step(gc_sha=NEW_GC, packs_sha=NEW_PACKS)
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.metadata["marble.result"], "unchanged")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.git_calls, [])
        self.assertEqual(len(self.head_calls), 2)


class SkipTest(StepCase):
    def test_non_pre_update_pass_skips(self):
        before = self.snapshot()
        result = self.run_step(kind="post-update")
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.summary, "Factory packs: skipped (not a pre-update pass).")
        self.assertEqual(result.metadata,
                         {"marble.result": "skipped", "marble.step": "factory-packs"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.head_calls, [])
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.git_calls, [])

    def test_accepted_pre_update_spellings_run(self):
        for kind in ("pre_update", "preupdate"):
            with self.subTest(kind=kind):
                self.clone = make_clone(self.root)
                factory_packs.CLONE = self.clone
                result = self.run_step(kind=kind)
                self.assertEqual(result.metadata["marble.result"], "applied")


class MalformedTest(StepCase):
    def test_malformed_line_fails_hard_without_writing(self):
        path = self.clone / "marble/city/pack.toml"
        lines = path.read_text().splitlines(keepends=True)
        lines[13] = f'  version = "sha:{OLD_GC}"\n'
        path.write_text("".join(lines))
        before = self.snapshot()
        result = self.run_step()
        self.assertEqual(result.outcome, "fail")
        self.assertEqual(result.metadata["marble.result"], "failed")
        self.assertIn("marble/city/pack.toml:14", result.summary)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.import_calls, [])
        self.assertEqual(self.git_calls, [])


class NativeBinaryTest(StepCase):
    def test_import_upgrade_invoked_with_explicit_binary_path(self):
        binary = self.root / "verified-native-gc"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        city = self.clone / "marble/city"
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(factory_packs, "GC", binary), \
                mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
            factory_packs.import_upgrade(city)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], [str(binary), "--city", str(city), "import", "upgrade"])
        self.assertNotIn("gc", calls[0][0][:1])

    def test_missing_binary_fails_hard(self):
        with mock.patch.object(factory_packs, "GC", self.root / "absent-gc"):
            with self.assertRaisesRegex(RuntimeError, "native gc binary .* is absent"):
                factory_packs.import_upgrade(self.clone / "marble/city")


class CommitTest(StepCase):
    def test_commit_includes_only_three_files_and_trailer(self):
        self.run_step()
        add = [args for clone, args in self.git_calls if args[0] == "add"]
        commit = [args for clone, args in self.git_calls if args[0] == "commit"]
        self.assertEqual(len(add), 1)
        self.assertEqual(len(commit), 1)
        self.assertEqual(list(add[0]), ["add", "--", *factory_packs.COMMIT_FILES])
        args = commit[0]
        self.assertEqual(args[:2], ("commit", "-q"))
        self.assertIn(f"Marble-Change: {factory_packs.PASS}/factory-packs", args)
        self.assertEqual([a for a in args if a in factory_packs.COMMIT_FILES], list(factory_packs.COMMIT_FILES))
        self.assertFalse(any("push" in a for a in args))
        self.assertFalse(any("push" in a for _, call in self.git_calls for a in call))
        self.assertEqual(self.results[-1][2]["marble.commit"], "cafebabe1234")


class UpstreamTest(StepCase):
    def test_ls_remote_uses_exact_urls_and_main_ref(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            sha = NEW_GC if args[2] == factory_packs.SOURCES["gascity"] else NEW_PACKS
            return subprocess.CompletedProcess(args, 0, f"{sha}\trefs/heads/main\n", "")

        with mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
            for name, url in factory_packs.SOURCES.items():
                self.assertEqual(factory_packs.upstream_head(url),
                                 NEW_GC if name == "gascity" else NEW_PACKS)
        self.assertEqual(calls, [
            ["git", "ls-remote", factory_packs.SOURCES["gascity"], "refs/heads/main"],
            ["git", "ls-remote", factory_packs.SOURCES["gascity-packs"], "refs/heads/main"],
        ])

    def test_bad_head_is_rejected(self):
        for output in (f"{'z' * 40}\trefs/heads/main\n", f"{NEW_GC}\trefs/tags/v1\n"):
            with self.subTest(output=output):
                def fake_run(args, **kwargs):
                    return subprocess.CompletedProcess(args, 0, output, "")

                with mock.patch.object(factory_packs.subprocess, "run", side_effect=fake_run):
                    with self.assertRaisesRegex(RuntimeError, "40-hex|no refs/heads/main"):
                        factory_packs.upstream_head(factory_packs.SOURCES["gascity"])


class FormulaOrderTest(unittest.TestCase):
    def test_factory_packs_runs_after_verify_and_before_factory_build(self):
        steps = tomllib.loads(FORMULA.read_text())["steps"]
        ids = [s["id"] for s in steps]
        self.assertEqual(ids[ids.index("verify") + 1], "factory-packs")
        self.assertEqual(ids[ids.index("factory-packs") + 1], "factory-build")
        packs = next(s for s in steps if s["id"] == "factory-packs")
        build = next(s for s in steps if s["id"] == "factory-build")
        self.assertEqual(packs["needs"], ["verify"])
        self.assertEqual(build["needs"], ["factory-packs"])
        self.assertEqual(packs["metadata"]["gc.run_target"], "runner")
        self.assertEqual(packs["metadata"]["marble.step"], "factory-packs")
        self.assertEqual(packs["metadata"]["marble.kind"], "{{kind}}")
        upgrade = next(s for s in steps if s["id"] == "factory-upgrade")
        self.assertEqual(upgrade["retry"]["max_attempts"], 3)
        self.assertEqual(upgrade["retry"]["on_exhausted"], "hard_fail")


if __name__ == "__main__":
    unittest.main()
