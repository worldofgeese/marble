#!/usr/bin/env python3
"""Tests for the gcreq formula copies (bead home-manager-1fzz): every gc pack
formula that gc doctor's formula-requirements check warned about is shadowed by
a copy on [requires] formula_compiler, the copies load after the gc pack in the
city and in the rig, and the city-local doctor check gc-formula-requires warns
when a copy drifts from its pinned upstream. Writes stay in temporary dirs.
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("gc_formula_requires",
                                              ASSETS / "gc-formula-requires.py")
req = importlib.util.module_from_spec(spec)
spec.loader.exec_module(req)

PACK = CITY / "packs" / "gc-formula-requires"
UPSTREAM = '''description = """
Uses the word contract = "graph.v2" in prose only.
"""
formula = "build-x"
version = 1
contract = "graph.v2"
extends = ["build-base"]

[[steps]]
id = "a"
'''


def toml(path):
    return tomllib.loads(path.read_text())


class Transform(unittest.TestCase):
    def test_contract_becomes_the_requires_block(self):
        out = req.transform(UPSTREAM)
        parsed = tomllib.loads(out)
        self.assertNotIn("contract", parsed)
        self.assertEqual(parsed["requires"], {"formula_compiler": ">=2.0.0"})
        self.assertEqual(parsed["extends"], ["build-base"])
        self.assertEqual(parsed["steps"], [{"id": "a"}])
        # Byte for byte the upstream file, minus the one line, plus the block.
        self.assertEqual(out, UPSTREAM.replace('contract = "graph.v2"\n', "") + req.REQUIRES)

    def test_no_copy_without_the_contract(self):
        self.assertIsNone(req.transform(UPSTREAM.replace('contract = "graph.v2"\n', "")))
        self.assertIsNone(req.transform(UPSTREAM + '\n[requires]\nformula_compiler = ">=2.0.0"\n'))


class Copies(unittest.TestCase):
    def test_every_copy_is_on_requires_and_recorded(self):
        manifest = json.loads((PACK / "upstream.json").read_text())
        copies = sorted(PACK.glob("formulas/*.toml"))
        self.assertEqual(len(copies), 34)
        self.assertEqual({p.stem for p in copies}, set(manifest["files"]))
        for path in copies:
            with self.subTest(path=path.name):
                parsed = toml(path)
                self.assertNotIn("contract", parsed)
                self.assertEqual(parsed["requires"], {"formula_compiler": ">=2.0.0"})
                self.assertEqual(parsed.get("formula", path.stem), path.stem)
                self.assertTrue(path.read_text().endswith(req.REQUIRES))

    def test_copies_record_the_gc_pack_they_shadow(self):
        manifest = json.loads((PACK / "upstream.json").read_text())
        source, _version = req.gc_pin()
        self.assertEqual(manifest["source"], source)
        self.assertTrue(manifest["source"].endswith("/gascity-packs/tree/main/gascity"))


class Imports(unittest.TestCase):
    def test_the_city_imports_the_copies_after_gc(self):
        imports = toml(CITY / "pack.toml")["imports"]
        self.assertEqual(imports["gcreq"], {"source": "./packs/gc-formula-requires"})
        # Gas City loads imports in sorted name order; the later layer wins.
        names = sorted(imports)
        self.assertGreater(names.index("gcreq"), names.index("gc"))
        self.assertEqual(toml(PACK / "pack.toml")["pack"]["name"], "gc-formula-requires")

    def test_the_rig_imports_them_too(self):
        city = toml(CITY / "city.toml")
        for imports in (city["defaults"]["rig"]["imports"],
                        *(r["imports"] for r in city["rigs"])):
            self.assertEqual(imports["gcreq"], {"source": "./packs/gc-formula-requires"})
            self.assertGreater(sorted(imports).index("gcreq"), sorted(imports).index("gc"))

    def test_doctor_runs_the_drift_check(self):
        checks = toml(CITY / "city.toml")["doctor"]["check"]
        check = next(c for c in checks if c["name"] == "gc-formula-requires")
        self.assertEqual(check["script"], "assets/gc-formula-requires.py")
        self.assertTrue(os.access(CITY / check["script"], os.X_OK))


class Drift(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cache = self.tmp / "cache"
        upstream = self.cache / "abc" / "gascity" / "formulas"
        upstream.mkdir(parents=True)
        (upstream / "build-x.formula.toml").write_text(UPSTREAM)
        (upstream / "plain.formula.toml").write_text('formula = "plain"\n')
        (upstream / "REQUIREMENTS.md").write_text("contract = \"graph.v2\"\n")
        self.pack_toml = self.tmp / "pack.toml"
        self.pin("sha:" + "1" * 40)
        self.pack = self.tmp / "pack"
        self.assertEqual(req.write(upstream, self.pack, self.pack_toml), ["build-x"])

    def pin(self, version):
        self.pack_toml.write_text(
            '[imports.gc]\nsource = "https://github.com/gastownhall/gascity-packs/tree/main/gascity"\n'
            f'version = "{version}"\n')

    def check(self):
        return req.check(self.pack, self.pack_toml, self.cache)

    def test_fresh_copies_pass(self):
        self.assertEqual(self.check(), ([], []))

    def test_a_moved_pin_warns(self):
        self.pin("sha:" + "2" * 40)
        problems, _ = self.check()
        self.assertIn("regenerate", problems[0])

    def test_an_edited_copy_warns(self):
        path = self.pack / "formulas" / "build-x.toml"
        path.write_text(path.read_text() + "# hand edit\n")
        problems, _ = self.check()
        self.assertIn("differs", problems[0])

    def test_an_unrecorded_or_missing_copy_warns(self):
        (self.pack / "formulas" / "stray.toml").write_text('formula = "stray"\n')
        (self.pack / "formulas" / "build-x.toml").unlink()
        problems, _ = self.check()
        self.assertEqual(len(problems), 2)

    def test_an_uncached_upstream_is_a_note_not_a_warning(self):
        shutil.rmtree(self.cache)
        problems, notes = self.check()
        self.assertEqual(problems, [])
        self.assertEqual(len(notes), 1)

    def test_refresh_follows_a_moved_pin_from_the_cache(self):
        # factory-packs moves the pin, then refreshes the copies from the
        # checkout `gc import upgrade` cached (2026-12-23 it did not).
        import subprocess
        repo = self.cache / "abc"
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "pin"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.pin("sha:" + head)
        self.assertIn("regenerate", self.check()[0][0])
        self.assertEqual(req.refresh(self.pack, self.pack_toml, self.cache), ["build-x"])
        self.assertEqual(self.check(), ([], []))
        self.pin("sha:" + "3" * 40)
        with self.assertRaises(FileNotFoundError):
            req.refresh(self.pack, self.pack_toml, self.cache)


if __name__ == "__main__":
    unittest.main()
