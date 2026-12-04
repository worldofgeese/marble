import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ASSETS / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWave7Improvements(unittest.TestCase):
    def test_lib_text_clip(self):
        from lib.text import clip
        self.assertEqual(clip("  hello  ", 10), "hello")
        self.assertEqual(clip("abcdefghij", 5), "abcd…")
        self.assertEqual(clip("abcdefghij", 5, tail=True), "…ghij")

    def test_fj_bump_verifies_sha256(self):
        fb = _load("factory_build_w7", "steps/factory-build.py")
        payload = b"fake-fj-tarball-bytes"
        expected_sha = hashlib.sha256(payload).hexdigest()
        release_json = json.dumps({
            "tag_name": "v0.8.0",
            "assets": [{
                "name": "forgejo-cli-x86_64-linux.tar.gz",
                "browser_download_url": "https://codeberg.org/example/fj.tar.gz",
            }],
        }).encode("utf-8")
        with mock.patch.object(fb, "_fetch_bytes", side_effect=[release_json, payload]):
            res = fb.fj_bump("ARG FJ_VERSION=0.7.0\nARG FJ_SHA256=abc\n")
        self.assertEqual(res, ("FJ", "0.7.0", "0.8.0", expected_sha))

    def test_simple_english_bump_updates_lock_and_skill(self):
        fb = _load("factory_build_w7_se", "steps/factory-build.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "marble" / "city" / ".agents" / "skills" / "simple-english").mkdir(parents=True)
            (root / "marble" / "city" / "skills-lock.json").write_text(json.dumps({
                "version": 2,
                "skills": {
                    "simple-english": {
                        "source": "AminBlg/SimpleEnglish",
                        "ref": "a" * 40,
                        "skillPath": "skills/simple-english/SKILL.md",
                        "computedHash": "old",
                    }
                }
            }), encoding="utf-8")
            (root / "marble" / "city" / ".agents" / "skills" / "simple-english" / "SKILL.md").write_text("old", encoding="utf-8")
            new_ref = "b" * 40
            new_body = b"# Simple English v2\n"
            with mock.patch.object(fb, "github", return_value={"sha": new_ref}), \
                 mock.patch.object(fb, "_fetch_bytes", return_value=new_body):
                res = fb.simple_english_bump(root)
            self.assertEqual(res, ("a" * 40, new_ref))
            lock = json.loads((root / "marble" / "city" / "skills-lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock["skills"]["simple-english"]["ref"], new_ref)
            self.assertEqual(lock["skills"]["simple-english"]["computedHash"], hashlib.sha256(new_body).hexdigest())
            self.assertEqual((root / "marble" / "city" / ".agents" / "skills" / "simple-english" / "SKILL.md").read_bytes(), new_body)

    def test_factory_packs_worktree_helper(self):
        fp = _load("factory_packs_w7", "steps/factory-packs.py")
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            clone = Path(tmp) / "clone"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
            subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(clone), "config", "user.name", "t"], check=True)
            (clone / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(clone), "add", "f.txt"], check=True)
            subprocess.run(["git", "-C", str(clone), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD:main"], check=True)
            wt = fp.prepare_worktree(clone, "ma-test")
            try:
                self.assertTrue((wt / "f.txt").exists())
                self.assertNotEqual(wt.resolve(), clone.resolve())
            finally:
                fp.cleanup_worktree(clone, wt)
                self.assertFalse(wt.exists())


if __name__ == "__main__":
    unittest.main()
