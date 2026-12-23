#!/usr/bin/env python3
"""marble_core/domain/quadlet.py: one reading of the bundle and of an image
reference, so a guard and a sensor cannot disagree."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
sys.dont_write_bytecode = True
from marble_core.domain import quadlet  # noqa: E402
from marble_core.domain.quadlet import ImageRef  # noqa: E402


class ImageRefTest(unittest.TestCase):
    def test_table(self):
        rows = [
            # raw, base, tag, digest, local
            ("docker.io/library/alpine:3.20", "docker.io/library/alpine", "3.20", "", False),
            ("docker.io/library/alpine", "docker.io/library/alpine", "", "", False),
            ("ghcr.io/x/app:v1@sha256:ab", "ghcr.io/x/app", "v1", "sha256:ab", False),
            ("ghcr.io/x/app@sha256:ab", "ghcr.io/x/app", "", "sha256:ab", False),
            ("registry:5000/app", "registry:5000/app", "", "", False),
            ("registry:5000/app:2", "registry:5000/app", "2", "", False),
            ("localhost/marble:latest", "localhost/marble", "latest", "", True),
            ("localhost:5000/app", "localhost:5000/app", "", "", False),
            ("marble/app:latest", "marble/app", "latest", "", True),
            ("goetia-dashboard.build", "goetia-dashboard.build", "", "", True),
            ("alpine:3", "alpine", "3", "", True),
            ("", "", "", "", False),
        ]
        for raw, base, tag, digest, local in rows:
            with self.subTest(raw=raw):
                ref = ImageRef.parse(raw)
                self.assertEqual((ref.base, ref.tag, ref.digest, ref.is_local), (base, tag, digest, local))

    def test_tag_or_latest(self):
        self.assertEqual(ImageRef.parse("quay.io/a/b").tag_or_latest, "latest")
        self.assertEqual(ImageRef.parse("quay.io/a/b:9").tag_or_latest, "9")

    def test_none(self):
        self.assertEqual(ImageRef.parse(None).base, "")


class SectionsTest(unittest.TestCase):
    BUNDLE = ("# FileName=web\n[Container]\nImage=a\nAutoUpdate=registry\n"
              "---\t\r\n"
              "# FileName=web\n[Build]\nImageTag=localhost/web\n"
              "--- \n"
              "[Unit]\nDescription=no name\n# FileName=db\n[Volume]\n")

    def test_parts_split_on_dashes_with_trailing_blanks_and_crlf(self):
        self.assertEqual(len(quadlet.parts(self.BUNDLE)), 3)
        self.assertEqual(quadlet.parts(None), [""])

    def test_sections_are_named_by_file_name_and_kind(self):
        found = quadlet.sections(self.BUNDLE)
        self.assertEqual(sorted(found), ["db.volume", "web.build", "web.container"])
        self.assertIn("Image=a", found["web.container"])

    def test_file_name_at_the_bottom_still_names_the_part(self):
        self.assertEqual(quadlet.file_name("[Volume]\n# FileName=db\r\n"), "db")

    def test_not_a_bundle_is_one_section(self):
        self.assertEqual(quadlet.sections("x", bundle=False, name="a.container"), {"a.container": "x"})

    def test_directives(self):
        part = "[Container]\nVolume=a:/a\nVolume = b:/b \r\nImage=\n"
        self.assertEqual(quadlet.directives(part, "Volume"), ["a:/a", "b:/b"])
        self.assertEqual(quadlet.directive(part, "Volume"), "b:/b")
        self.assertIsNone(quadlet.directive(part, "Image"))
        self.assertIsNone(quadlet.directive(part, "HealthCmd"))


if __name__ == "__main__":
    unittest.main()
