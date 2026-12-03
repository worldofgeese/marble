import importlib.util
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("floating_updates", ROOT / "marble/city/assets/floating_updates.py")
fu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fu)


class FloatingUpdatesTests(unittest.TestCase):
    def test_validate_updates_requires_one_valid_decision_per_floating_unit(self):
        floating = [{"unit": "readeck.service"}, {"unit": "miniflux.service"}]
        self.assertTrue(fu.validate_updates({"changes": []}, floating))
        bad = {"updates": [{"unit": "readeck.service", "action": "bogus", "reason": "", "notes_url": "not-url"}]}
        probs = fu.validate_updates(bad, floating)
        self.assertTrue(any("invalid action" in p for p in probs))
        self.assertTrue(any("missing a reason" in p for p in probs))
        self.assertTrue(any("notes_url" in p for p in probs))
        self.assertTrue(any("miniflux.service" in p for p in probs))

        good = {
            "updates": [
                {"unit": "readeck.service", "action": "let-update", "reason": "minor bugfixes", "notes_url": "https://example.com/r1"},
                {"unit": "miniflux.service", "action": "prepare", "reason": "new env var needed", "notes_url": "https://example.com/r2"},
            ]
        }
        self.assertEqual(fu.validate_updates(good, floating), [])

    def test_resolve_decision_holds_migration_until_enabled(self):
        entry = {"unit": "tracearr-db.service", "action": "migration", "reason": "major bump", "notes_url": "https://example.com/m"}
        held = fu.resolve_decision(entry, migration_enabled=False)
        self.assertEqual(held["effective"], "hold")
        self.assertEqual(held["route"], "hold")
        active = fu.resolve_decision(entry, migration_enabled=True)
        self.assertEqual(active["route"], "marble-migration")
        prep = fu.resolve_decision({"unit": "a.service", "action": "prepare", "reason": "cfg", "notes_url": "https://x"})
        self.assertEqual(prep["route"], "marble-change")

    def test_format_updates_lines_renders_report_section(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            (p / "classify.json").write_text(json.dumps({
                "updates": [{"unit": "readeck.service", "action": "let-update", "reason": "safe patch", "notes_url": "https://example.com/v2"}]
            }))
            lines = fu.format_updates_lines(p)
            self.assertEqual(lines[0], "Pre-update decisions:")
            self.assertIn("readeck.service: let-update", lines[1])
            self.assertIn("https://example.com/v2", lines[1])

    def test_digest_snapshot_diff_and_post_update_plan(self):
        with tempfile.TemporaryDirectory() as d:
            snap_path = pathlib.Path(d) / "digests.json"
            prev = fu.save_digest_snapshot([
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "readeck.service"}, "Image": "codeberg.org/readeck/readeck:latest", "ImageID": "sha256:aaa"},
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "miniflux.service"}, "Image": "ghcr.io/miniflux/miniflux:latest", "ImageID": "sha256:bbb"},
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "radicale.service"}, "Image": "ghcr.io/kozea/radicale:latest", "ImageID": "sha256:ccc"},
            ], snap_path)
            cur = [
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "readeck.service"}, "Image": "codeberg.org/readeck/readeck:latest", "ImageID": "sha256:aaa2"},
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "miniflux.service"}, "Image": "ghcr.io/miniflux/miniflux:latest", "ImageID": "sha256:bbb2"},
                {"Labels": {"PODMAN_SYSTEMD_UNIT": "radicale.service"}, "Image": "ghcr.io/kozea/radicale:latest", "ImageID": "sha256:ccc"},
            ]
            journal = "podman-auto-update: rolled back unit miniflux.service\n"
            diff = fu.diff_overnight_updates(prev, cur, journal)
            self.assertEqual([u["unit"] for u in diff["updated"]], ["miniflux.service", "readeck.service"])
            self.assertEqual(diff["auto_rolled_back"], ["miniflux.service"])

            plan = fu.build_post_update_plan(diff, {"readeck.service": {"ok": False, "error": "HTTP 500"}})
            self.assertEqual(plan["auto_rolled_back"], ["miniflux.service"])
            self.assertEqual(plan["healthy"], [])
            self.assertEqual(len(plan["remediations"]), 1)
            self.assertEqual(plan["remediations"][0]["unit"], "readeck.service")
            self.assertEqual(plan["remediations"][0]["previous_digest"], "sha256:aaa")


if __name__ == "__main__":
    unittest.main()
