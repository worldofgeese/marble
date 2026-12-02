#!/usr/bin/env python3
"""Contract tests for home-manager-832c.9.1 (rolling Gas City edge build + aligned packs)."""
import importlib.util
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
CITY = TESTS.parent
MARBLE = CITY.parent
STEPS = CITY / "assets" / "steps"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


factory_build = load_module("factory_build_edge_test", STEPS / "factory-build.py")
factory_packs = load_module("factory_packs_edge_test", STEPS / "factory-packs.py")

GOOD_COMMIT = "a83a63d2da5fe942aa557781ea0089483ecd90a9"
OLD_COMMIT = "1" * 40
GOOD_SHA = "e7c8d0e316c07bab0f58a6cdbb18695611eca077fd62a197cba36670bbd21d86"
OLD_SHA = "0" * 64


class FactoryEdgeBuildTest(unittest.TestCase):
    def test_containerfile_pins_edge_commit_and_label(self):
        text = (MARBLE / "Containerfile").read_text(encoding="utf-8")
        self.assertIn("ARG GC_VERSION=edge", text)
        self.assertRegex(text, r"(?m)^ARG GC_COMMIT=[0-9a-f]{40}$")
        self.assertRegex(text, r"(?m)^ARG GC_SHA256=[0-9a-f]{64}$")
        self.assertIn("releases/download/edge/gascity_edge_linux_amd64.tar.gz", text)
        self.assertIn('LABEL org.marble.gascity.commit="${GC_COMMIT}"', text)

    def test_edge_bump_accepts_good_digest(self):
        cf = (
            f"ARG GC_VERSION=edge\nARG GC_COMMIT={OLD_COMMIT}\nARG GC_SHA256={OLD_SHA}\n"
            f'fetch gc.tgz "https://github.com/gastownhall/gascity/releases/download/edge/{factory_build.EDGE_ASSET}" "$GC_SHA256"\n'
        )

        def fake_github(path):
            if path.endswith("/releases/tags/edge"):
                return {
                    "body": f"Rolling build of gascity main @ {GOOD_COMMIT}.",
                    "assets": [{"name": factory_build.EDGE_ASSET, "digest": f"sha256:{GOOD_SHA}"}],
                }
            if path.endswith("/git/ref/tags/edge"):
                return {"object": {"sha": GOOD_COMMIT}}
            raise AssertionError(f"unexpected github path: {path}")

        with mock.patch.object(factory_build, "github", side_effect=fake_github):
            res = factory_build.edge_bump(cf)
        self.assertIsNotNone(res)
        self.assertTrue(res["changed"])
        self.assertEqual(res["commit"], GOOD_COMMIT)
        self.assertEqual(res["sha"], GOOD_SHA)

    def test_edge_bump_refuses_bad_or_missing_digest(self):
        cf = (
            f"ARG GC_VERSION=edge\nARG GC_COMMIT={OLD_COMMIT}\nARG GC_SHA256={OLD_SHA}\n"
            f'fetch gc.tgz "https://github.com/gastownhall/gascity/releases/download/edge/{factory_build.EDGE_ASSET}" "$GC_SHA256"\n'
        )

        for bad_digest in ("", "sha256:not-hex", "md5:" + "a" * 32, "sha256:" + "a" * 63):
            def fake_github(path, d=bad_digest):
                if path.endswith("/releases/tags/edge"):
                    return {"assets": [{"name": factory_build.EDGE_ASSET, "digest": d}]}
                return {"object": {"sha": GOOD_COMMIT}}

            with mock.patch.object(factory_build, "github", side_effect=fake_github):
                with self.assertRaisesRegex(RuntimeError, "refusing build"):
                    factory_build.edge_bump(cf)

    def test_edge_bump_refuses_commit_body_mismatch(self):
        cf = (
            f"ARG GC_VERSION=edge\nARG GC_COMMIT={OLD_COMMIT}\nARG GC_SHA256={OLD_SHA}\n"
            f'fetch gc.tgz "https://github.com/gastownhall/gascity/releases/download/edge/{factory_build.EDGE_ASSET}" "$GC_SHA256"\n'
        )

        def fake_github(path):
            if path.endswith("/releases/tags/edge"):
                return {
                    "body": f"Rolling build of gascity main @ {'f' * 40}.",
                    "assets": [{"name": factory_build.EDGE_ASSET, "digest": f"sha256:{GOOD_SHA}"}],
                }
            return {"object": {"sha": GOOD_COMMIT}}

        with mock.patch.object(factory_build, "github", side_effect=fake_github):
            with self.assertRaisesRegex(RuntimeError, "disagrees"):
                factory_build.edge_bump(cf)

    def test_factory_packs_reads_containerfile_gc_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "marble").mkdir()
            (root / "marble" / "Containerfile").write_text(
                f"ARG GC_VERSION=edge\nARG GC_COMMIT={GOOD_COMMIT}\n", encoding="utf-8"
            )
            self.assertEqual(factory_packs.containerfile_gc_commit(root), GOOD_COMMIT)

    def test_factory_packs_returns_none_without_gc_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(factory_packs.containerfile_gc_commit(Path(tmp)))


if __name__ == "__main__":
    unittest.main()
