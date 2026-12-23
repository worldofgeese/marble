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


def _tarball(members):
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestWave7Improvements(unittest.TestCase):
    def test_lib_text_clip(self):
        from lib.text import clip
        self.assertEqual(clip("  hello  ", 10), "hello")
        self.assertEqual(clip("abcdefghij", 5), "abcd…")
        self.assertEqual(clip("abcdefghij", 5, tail=True), "…ghij")

    def test_fj_bump_verifies_sha256(self):
        fb = _load("factory_build_w7", "steps/factory-build.py")
        payload = _tarball({"fj": b"\x7fELF"})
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

    def test_fj_bump_refuses_an_asset_that_is_not_the_listed_fj_tarball(self):
        fb = _load("factory_build_w7_fj", "steps/factory-build.py")
        good = _tarball({"fj": b"\x7fELF"})
        for blob, size in ((b"not a tarball", None), (_tarball({"README": b"x"}), None), (good, len(good) + 1)):
            release_json = json.dumps({"tag_name": "v0.8.0", "assets": [{
                "name": "forgejo-cli-x86_64-linux.tar.gz", "size": size,
                "browser_download_url": "https://codeberg.org/example/fj.tar.gz"}]}).encode()
            with mock.patch.object(fb, "_fetch_bytes", side_effect=[release_json, blob]):
                self.assertIsNone(fb.fj_bump("ARG FJ_VERSION=0.7.0\n"))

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
            answers = {"/repos/AminBlg/SimpleEnglish/releases/latest": {"tag_name": "v3.0.2"},
                       "/repos/AminBlg/SimpleEnglish/commits/v3.0.2": {"sha": new_ref}}
            with mock.patch.object(fb, "github", side_effect=answers.get), \
                 mock.patch.object(fb, "_fetch_bytes", return_value=new_body):
                res = fb.simple_english_bump(root)
            self.assertEqual(res, ("a" * 40, new_ref))
            lock = json.loads((root / "marble" / "city" / "skills-lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock["skills"]["simple-english"]["ref"], new_ref)
            self.assertEqual(lock["skills"]["simple-english"]["release"], "v3.0.2")
            self.assertEqual(lock["skills"]["simple-english"]["computedHash"], hashlib.sha256(new_body).hexdigest())
            self.assertEqual((root / "marble" / "city" / ".agents" / "skills" / "simple-english" / "SKILL.md").read_bytes(), new_body)

    def test_a_skill_without_a_release_stays_put(self):
        """A skill moves to a tagged release only, never to main's tip."""
        fb = _load("factory_build_w7_se2", "steps/factory-build.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "marble" / "city" / ".agents" / "skills" / "humanizer" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("old", encoding="utf-8")
            (root / "marble" / "city" / "skills-lock.json").write_text(json.dumps({"skills": {
                "humanizer": {"source": "blader/humanizer", "ref": "a" * 40, "skillPath": "SKILL.md"}}}))
            for release in ({}, {"tag_name": "v6", "prerelease": True}):
                with mock.patch.object(fb, "github", return_value=release), \
                        mock.patch.object(fb, "_fetch_bytes") as fetch:
                    self.assertIsNone(fb.simple_english_bump(root))
                    fetch.assert_not_called()
            self.assertEqual(skill.read_text(), "old")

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
