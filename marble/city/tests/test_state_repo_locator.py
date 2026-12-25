"""One locator for the state repo (ADR-0015 step 2, Forgejo #1113).

Marble found openclaw-config twelve different ways (docs/research/
2026-12-21-marble-split-coupling.md). After the split the state repo is a
different repository from Marble's own, so every step must name it through
marble_core.adapters.state_repo, and nowhere else.
"""
import ast
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
from marble_core.adapters import state_repo  # noqa: E402
from marble_core.ports.state_repo import StateRepoLocation  # noqa: E402


class Locate(unittest.TestCase):
    def test_defaults_are_todays_paths(self):
        loc = state_repo.locate({})
        self.assertEqual(loc.clone, "/srv/marble/openclaw-config")
        self.assertEqual(loc.host_checkout, "~/openclaw-config")
        self.assertEqual(loc.stack_name, "openclaw-config")
        self.assertEqual(loc.issues, "kypris/openclaw-config")
        self.assertEqual(loc.bundle, "/srv/marble/openclaw-config/openclaw.quadlets")

    def test_settings_override_each_part(self):
        loc = state_repo.locate({"MARBLE_STATE_REPO": "/srv/marble/state",
                                 "MARBLE_STATE_HOST_CHECKOUT": "~/homelab",
                                 "MARBLE_ISSUES_REPO": "kypris/homelab"})
        self.assertEqual((loc.clone, loc.host_checkout, loc.stack_name, loc.issues),
                         ("/srv/marble/state", "~/homelab", "homelab", "kypris/homelab"))

    def test_the_old_classify_setting_still_names_the_clone(self):
        self.assertEqual(state_repo.locate({"MARBLE_REPO": "/tmp/x"}).clone, "/tmp/x")
        self.assertEqual(state_repo.locate({"MARBLE_REPO": "/tmp/x", "MARBLE_STATE_REPO": "/tmp/y"}).clone,
                         "/tmp/y")

    def test_an_empty_setting_is_unset(self):
        self.assertEqual(state_repo.locate({"MARBLE_STATE_REPO": ""}).clone, "/srv/marble/openclaw-config")

    def test_a_relative_clone_is_refused(self):
        with self.assertRaises(ValueError):
            state_repo.locate({"MARBLE_STATE_REPO": "openclaw-config"})

    def test_a_host_checkout_that_is_not_a_plain_path_is_refused(self):
        # It goes into `cd <checkout>` on the host unquoted, so ~ still expands.
        for bad in ("~/x; rm -rf ~", "~/a b", "$HOME/x", "x", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                StateRepoLocation(clone="/c", host_checkout=bad, issues="kypris/x")

    def test_issues_must_be_owner_slash_name(self):
        with self.assertRaises(ValueError):
            state_repo.locate({"MARBLE_ISSUES_REPO": "openclaw-config"})

    def test_marbles_own_clone_defaults_to_the_state_clone(self):
        self.assertEqual(state_repo.marble_source({}), "/srv/marble/openclaw-config")
        self.assertEqual(state_repo.marble_source({"MARBLE_STATE_REPO": "/srv/s"}), "/srv/s")
        self.assertEqual(state_repo.marble_source({"MARBLE_SRC_REPO": "/srv/marble/marble"}), "/srv/marble/marble")
        with self.assertRaises(ValueError):
            state_repo.marble_source({"MARBLE_SRC_REPO": "marble"})


# Strings that name the state repo. Only the adapter may hold them.
NAMES = ("/srv/marble/openclaw-config", "~/openclaw-config", "kypris/openclaw-config")
ALLOWED = {ASSETS / "marble_core" / "adapters" / "state_repo.py"}


def _docstrings(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                yield body[0].value


class ContainerEnvironment(unittest.TestCase):
    """ma-0yxc860c: a check runs with Gas City's reduced environment; the
    container's own still names Marble's clone."""
    def environ(self, text):
        path = Path(tempfile.mkdtemp()) / "environ"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_bytes(text)
        return str(path)
    def test_the_containers_marble_settings_are_read(self):
        path = self.environ(b"PATH=/bin\0MARBLE_SRC_REPO=/srv/marble/marble\0MARBLE_SRC_SLUG=kypris/marble\0")
        self.assertEqual(state_repo._container_env(path),
                         {"MARBLE_SRC_REPO": "/srv/marble/marble", "MARBLE_SRC_SLUG": "kypris/marble"})
    def test_an_unreadable_environment_is_empty(self):
        self.assertEqual(state_repo._container_env("/nonexistent/environ"), {})
    def test_a_check_without_the_setting_gets_the_containers(self):
        path = self.environ(b"MARBLE_SRC_REPO=/srv/marble/marble\0")
        with patch.object(state_repo, "CONTAINER_ENV", path), \
             patch.dict(os.environ, {"PATH": "/bin"}, clear=True):
            self.assertEqual(state_repo.marble_source(), "/srv/marble/marble")
        with patch.object(state_repo, "CONTAINER_ENV", path), \
             patch.dict(os.environ, {"MARBLE_SRC_REPO": "/srv/x"}, clear=True):
            self.assertEqual(state_repo.marble_source(), "/srv/x")


class TwoClones(unittest.TestCase):
    """ADR-0015 step 5: the lanes' clones, one directory until step 6."""

    def test_marbles_slug_defaults_to_the_state_repos(self):
        self.assertEqual(state_repo.marble_slug({}), "kypris/openclaw-config")
        self.assertEqual(state_repo.marble_slug({"MARBLE_SRC_SLUG": "kypris/marble"}), "kypris/marble")
        with self.assertRaises(ValueError):
            state_repo.marble_slug({"MARBLE_SRC_SLUG": "marble"})

    def test_one_clone_holds_both_lanes_until_the_split(self):
        self.assertEqual(state_repo.lane_clones("/srv/a", "/srv/a"), [(("state", "marble"), "/srv/a")])
        self.assertEqual(state_repo.lane_clones("/srv/a", "/srv/a/"), [(("state", "marble"), "/srv/a")])
        self.assertEqual(state_repo.lane_clones("/srv/a", "/srv/b"),
                         [(("state",), "/srv/a"), (("marble",), "/srv/b")])

    def test_clone_path_prints_the_locators_clones(self):
        import subprocess
        script = ASSETS / "clone-path.py"
        env = {"PATH": "/usr/bin:/bin", "MARBLE_SRC_REPO": "/srv/marble/marble"}
        out = lambda lane: subprocess.run([sys.executable, str(script), lane], env=env,
                                          capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out("marble"), "/srv/marble/marble")
        self.assertEqual(out("state"), "/srv/marble/openclaw-config")
        self.assertEqual(subprocess.run([sys.executable, str(script)], env=env,
                                        capture_output=True).returncode, 2)


class OneLocator(unittest.TestCase):
    def test_no_step_or_check_names_the_state_repo_itself(self):
        found = []
        for path in sorted(ASSETS.rglob("*.py")):
            if path in ALLOWED or "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(), str(path))
            docs = set(map(id, _docstrings(tree)))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and id(node) not in docs and any(n in node.value for n in NAMES)):
                    found.append(f"{path.relative_to(ASSETS)}:{node.lineno}")
        self.assertEqual(found, [], "name the state repo through marble_core.adapters.state_repo")

    def test_no_prompt_or_formula_names_a_clone_by_its_path(self):
        # ADR-0015 step 5.7: after step 6 Marble's clone is not the state
        # clone, so prompts and formulas ask clone-path.py for each.
        city = ASSETS.parent
        texts = [*(city / "formulas").glob("*.toml"), *(city / "agents").rglob("*.md")]
        self.assertTrue(texts)
        found = [str(path.relative_to(city)) for path in texts if "/srv/marble/openclaw-config" in path.read_text()]
        self.assertEqual(found, [], "name a clone with python3 /srv/marble/city/assets/clone-path.py")


if __name__ == "__main__":
    unittest.main()
