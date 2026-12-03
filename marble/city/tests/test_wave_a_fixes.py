import importlib.util
import pathlib
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WaveAFixesTests(unittest.TestCase):
    def test_deploy_host_script_preserves_dropin_subdir(self):
        deploy = _load("deploy_step", "marble/city/assets/steps/deploy.py")
        script = deploy.host_script(
            ["systemd/user/podman-auto-update.service.d/20-backup-first.conf"],
            [],
        )
        self.assertIn(
            "install -D -m 644 systemd/user/podman-auto-update.service.d/20-backup-first.conf "
            "~/.config/systemd/user/podman-auto-update.service.d/20-backup-first.conf || exit 12",
            script,
        )

    def test_quadlet_drift_unlisted_reports_orphaned_quadlet_not_backups(self):
        qd = _load("quadlet_drift", "quadlet-drift.py")
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            (p / ".openclaw.app").write_text("known.container\n")
            (p / "known.container").write_text("[Container]\n")
            (p / "stranded.container").write_text("[Container]\n")
            (p / "known.container.bak-20261030").write_text("[Container]\n")
            self.assertEqual(qd.unlisted(d), ["stranded.container"])

    def test_model_catalog_maps_kg_and_cf_aliases(self):
        mc = _load("model_catalog", "marble/city/assets/model_catalog.py")
        parsed = mc.parse_gateway({
            "providers": {
                "kg": {"models": ["kilo/m1"]},
                "cf": {"models": ["@cf/meta/llama-3.3"]},
                "nvidia": {"models": ["nvidia/nemotron"]},
            }
        })
        self.assertEqual(parsed["kilo-gateway"], ["kilo/m1"])
        self.assertEqual(parsed["cloudflare-ai"], ["@cf/meta/llama-3.3"])
        self.assertEqual(parsed["nvidia"], ["nvidia/nemotron"])

    def test_watchdog_quotes_latest_failure_reason(self):
        wd = _load("marble_watchdog", "marble/marble-watchdog.py")
        now = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
        roots = [
            {
                "id": f"ma-f{i}",
                "title": "maintenance-pass",
                "status": "closed",
                "created_by": "controller",
                "created_at": f"2026-12-03T1{i}:00:00Z",
                "closed_at": f"2026-12-03T1{i}:30:00Z",
                "metadata": {
                    "gc.formula_name": "maintenance-pass",
                    "gc.outcome": "fail",
                    "marble.failing": "yes",
                    "marble.failure_reason": f"reason-{i}",
                },
            }
            for i in range(wd.FAILS_IN_A_ROW)
        ]
        orig_hist = wd.history
        orig_mail = wd.unsent_mail
        orig_win = wd.windows
        try:
            wd.history = lambda _now: ([], roots)
            wd.unsent_mail = lambda: []
            wd.windows = lambda _o=None: []
            found = wd.check(now)
        finally:
            wd.history = orig_hist
            wd.unsent_mail = orig_mail
            wd.windows = orig_win
        self.assertIsNotNone(found["failing"])
        self.assertIn(f"Latest failure: reason-{wd.FAILS_IN_A_ROW - 1}.", found["failing"][0])

    def test_city_apply_preserves_live_suspended_true(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            repo = base / "repo"
            city = base / "city"
            (repo / "marble" / "city" / "agents" / "runner").mkdir(parents=True)
            (repo / "marble" / "city" / "city.toml").write_text("[workspace]\nname = \"t\"\n")
            (repo / "marble" / "city" / "agents" / "runner" / "agent.toml").write_text("name = \"runner\"\n")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            (city / "agents" / "runner").mkdir(parents=True)
            (city / "city.toml").write_text("[workspace]\nname = \"t\"\n")
            (city / "agents" / "runner" / "agent.toml").write_text("name = \"runner\"\n\nsuspended = true\n")
            # Run --check: live suspended=true should NOT report drift against tracked file without suspended key
            res = subprocess.run(
                [str(ROOT / "marble" / "city-apply.sh"), "--check", str(repo)],
                env={"PATH": "/usr/bin:/bin", "MARBLE_CITY": str(city)},
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
