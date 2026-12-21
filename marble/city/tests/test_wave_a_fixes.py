import importlib.util
import pathlib
import subprocess
import tempfile
import unittest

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
