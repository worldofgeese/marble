"""The pass reaches every provider through OmniRoute (bead home-manager-832c.10.23).

The marble container mounts one inference credential, the restricted gateway
key. The raw provider keys and the dashboard password mount only into the
omniroute-admin@ oneshot, which Marble starts over her host shell to re-rank
the combo, keep the key's models and refresh the catalog.
"""
import contextlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
REPO = CITY.parents[1]
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("omniroute_free_gw", ASSETS / "omniroute-free.py")
omniroute_free = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omniroute_free)
import omniroute_admin  # noqa: E402

DEFS = omniroute_free.read_defs()
ADMIN_UNIT = REPO / "systemd" / "user" / "omniroute-admin@.service"
INFERENCE = "factory_omniroute_api_key"
# Every credential that is not the pass's own inference key.
RAW = sorted({conn[key] for conn in DEFS["connections"]
              for key in ("secret", "account_secret") if conn.get(key)}
             | {omniroute_free.PASSWORD_SECRET})


def marble_section():
    text = (REPO / "openclaw.quadlets").read_text()
    parts = [part for part in re.split(r"^---[ \t]*$", text, flags=re.M)
             if re.search(r"^# FileName=marble$", part, flags=re.M) and "[Container]" in part]
    assert len(parts) == 1, len(parts)
    return parts[0]


class Mounts(unittest.TestCase):
    def test_no_raw_provider_secret_is_mounted_into_marble(self):
        mounted = re.findall(r"^Secret=([\w-]+)", marble_section(), flags=re.M)
        self.assertIn(INFERENCE, mounted)
        self.assertEqual([name for name in mounted if name in RAW], [])
        self.assertFalse([name for name in mounted if "omniroute" in name and name != INFERENCE])

    def test_ssh_config_and_known_hosts_mount_from_the_checkout(self):
        # home-manager-832c.12.15: a Host entry must not wait for an image build.
        section = marble_section()
        for name, target in (("ssh_config", "/etc/ssh/ssh_config.d/50-marble.conf"),
                             ("known_hosts", "/etc/ssh/marble_known_hosts")):
            self.assertIn(f"\nVolume=/var/home/worldofgeese/openclaw-config/marble/{name}:"
                          f"{target}:ro,Z\n", section)
            self.assertTrue((REPO / "marble" / name).is_file())

    def test_ssh_config_names_where_the_host_forced_command_lives(self):
        # home-manager-832c.12.21: a review read ~/.ssh/authorized_keys, found no
        # command=, and reported the forced command missing; it lives in
        # authorized_keys.d/marble and is the logging-only marble/host-shell.sh.
        comment = (REPO / "marble" / "ssh_config").read_text().split("\nHost ", 1)[0]
        self.assertIn("~/.ssh/authorized_keys.d/marble", comment)
        self.assertIn("marble/host-shell.sh", comment)
        self.assertIn("journalctl -t marble -g '^ssh: '", comment)
        shell = (REPO / "marble" / "host-shell.sh").read_text()
        self.assertIn("logger -t marble --size 65536 -- \"ssh: $(redact \"$cmd\")\"\nexec bash -c \"$cmd\"", shell)

    def test_entrypoint_mounts_from_the_checkout_and_uses_marbles_token(self):
        # home-manager-832c.12.10.1: Forgejo as user marble, never the kypris token.
        section = marble_section()
        self.assertIn("\nVolume=/var/home/worldofgeese/openclaw-config/marble/entrypoint.sh:"
                      "/usr/local/bin/marble-entrypoint:ro,Z\n", section)
        # ADR-0007 (bead home-manager-832c.12.25): marble's all-scopes token, at
        # the path the city reads.
        self.assertIn("\nSecret=marble_forgejo_admin_token,type=mount,target=marble_forgejo_token,"
                      "uid=1000,gid=1000,mode=0400\n", section)
        self.assertNotIn("Secret=factory_forgejo_token", section)
        entrypoint = (REPO / "marble" / "entrypoint.sh").read_text()
        self.assertIn("echo username=marble;", entrypoint)
        self.assertNotIn("factory_forgejo_token", entrypoint)

    def test_the_admin_unit_mounts_every_secret_the_applier_reads(self):
        unit = ADMIN_UNIT.read_text()
        mounted = re.findall(r"--secret ([\w-]+),type=mount,uid=1000,gid=1000,mode=0400", unit)
        self.assertEqual(sorted(set(mounted) - {INFERENCE}), RAW)
        self.assertIn(INFERENCE, mounted)  # --verify proves the guard with it
        self.assertNotIn("type=env", unit)

    def test_the_admin_unit_is_a_oneshot_on_the_work_volume_not_the_marble_image(self):
        unit = ADMIN_UNIT.read_text()
        self.assertIn("Type=oneshot", unit)
        self.assertIn("--volume openclaw_marble_work:/srv/marble", unit)
        self.assertIn("--network openclaw_default", unit)
        # marble-upgrade.py pins the one Image=localhost/marble: line in the quadlets.
        body = "\n".join(line for line in unit.splitlines() if not line.startswith("#"))
        self.assertNotIn("localhost/marble", body)
        self.assertIn("    docker.io/library/python:3.12-slim \\\n", unit)
        self.assertIn("python3 /srv/marble/city/assets/omniroute_admin.py serve %i", unit)

    def test_the_marble_unit_comment_no_longer_says_the_config_holds_no_key(self):
        section = marble_section()
        self.assertNotIn("It holds no key: passes run on", section)
        self.assertIn("omniroute-admin@.service", section)

    def test_the_rehearsal_mounts_the_key_the_config_reads(self):
        text = (ASSETS / "steps" / "factory-upgrade.py").read_text()
        self.assertIn(f"--secret {INFERENCE},uid=1000,gid=1000,mode=0400", text)
        for name in RAW:
            self.assertNotIn(f"--secret {name}", text)


class RestrictedKey(unittest.TestCase):
    def setUp(self):
        self.allow = omniroute_free.combo_models(omniroute_free.read_providers(), DEFS)
        self.keyed = omniroute_free.key_models(self.allow, DEFS)

    def state(self, key):
        return {"connections": [], "combo": None, "key": key}

    def test_the_key_names_every_allowlist_model_and_the_combo(self):
        change = omniroute_free.key_change(DEFS, self.keyed, self.state(
            {"id": "k", "name": "marble", "modelAccessMode": "restricted",
             "allowedModels": [], "allowedCombos": ["combo/marble-free"]}))
        self.assertEqual(change["action"], "update")
        self.assertEqual(change["drift"], ["allowedModels"])
        want = omniroute_free.key_models(self.allow, DEFS)
        self.assertEqual(change["allowedModels"], want)
        self.assertIn("groq/whisper-large-v3-turbo", want)
        self.assertNotIn("groq/whisper-large-v3-turbo", self.allow)
        self.assertEqual(change["allowedCombos"], ["combo/marble-free"])

    def test_a_key_that_already_matches_is_unchanged_in_any_order(self):
        change = omniroute_free.key_change(DEFS, self.keyed, self.state(
            {"id": "k", "name": "marble", "modelAccessMode": "restricted",
             "allowedModels": list(reversed(self.keyed)),
             "allowedCombos": ["combo/marble-free"]}))
        self.assertEqual(change["action"], "unchanged")

    def test_an_open_key_is_restricted_again(self):
        change = omniroute_free.key_change(DEFS, self.keyed, self.state(
            {"id": "k", "name": "marble", "modelAccessMode": "all",
             "allowedModels": self.keyed, "allowedCombos": ["combo/marble-free"]}))
        self.assertEqual(change["action"], "update")
        self.assertIn("modelAccessMode", change["drift"])

    def test_a_missing_key_fails_the_apply_and_is_never_minted(self):
        calls = []
        plan = {"create": [], "update": [], "combo": {
            "action": "unchanged", "id": "c", "name": "marble-free",
            "models": self.allow, "strategy": "priority"},
                "key": omniroute_free.key_change(DEFS, self.keyed, self.state(None))}
        report = omniroute_free.apply_changes(plan, DEFS, lambda *a: calls.append(a))
        self.assertEqual(report["failed"], [{"key": "marble",
                                             "error": "the gateway holds no key by this name"}])
        self.assertFalse([call for call in calls if "/api/keys" in call[1]])

    def test_the_apply_patches_the_key_without_a_refused_provider(self):
        calls = []

        def call(method, path, body=None):
            calls.append((method, path, body))
            if method == "POST" and path == "/api/providers":
                raise omniroute_free.Rejected("502")
            return {}

        plan = {"create": [{"provider": "kilo-gateway", "name": "k", "url": "u"}],
                "update": [], "combo": {"action": "unchanged", "id": "c",
                                        "name": "marble-free", "models": self.allow,
                                        "strategy": "priority"},
                "key": omniroute_free.key_change(DEFS, self.keyed, self.state(
                    {"id": "key-1", "name": "marble", "modelAccessMode": "restricted",
                     "allowedModels": [], "allowedCombos": []}))}
        omniroute_free.apply_changes(plan, DEFS, call, lambda name: "placeholder")
        patch = [body for method, path, body in calls if path == "/api/keys/key-1"]
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0]["allowedCombos"], ["combo/marble-free"])
        self.assertEqual(patch[0]["modelAccessMode"], "restricted")
        self.assertTrue(patch[0]["allowedModels"])
        self.assertFalse([ref for ref in patch[0]["allowedModels"]
                          if ref.startswith("kilo-gateway/")])

    def test_read_state_keeps_only_the_keys_public_fields(self):
        class Api:
            def call(self, method, path, body=None, timeout=None):
                return {"/api/providers": {"connections": []},
                        "/api/combos": {"combos": []},
                        "/api/keys": {"keys": [{"id": "k", "name": "marble",
                                                "key": "sk-not-printed",
                                                "allowedModels": ["groq/x"]}]}}[path]

        state = omniroute_free.read_state(Api(), DEFS)
        self.assertEqual(state["key"]["allowedModels"], ["groq/x"])
        self.assertNotIn("sk-not-printed", json.dumps(state))


class GuardRoutes(unittest.TestCase):
    def test_each_provider_route_is_probed_and_an_alias_listing_is_allowlisted(self):
        keyed = ["groq/openai/gpt-oss-120b", "cloudflare-ai/@cf/meta/llama"]
        seen = []

        def request(url, method="GET", body=None, headers=None, timeout=None, opener=None):
            if url.endswith("/v1/models"):
                if not headers:
                    return 401, None
                return 200, {"data": [{"id": "marble-free"}, {"id": "groq/openai/gpt-oss-120b"},
                                      {"id": "cf/@cf/meta/llama"}]}
            seen.append(body["model"])
            if body["model"] == omniroute_free.FORBIDDEN_MODEL:
                return 403, {}
            if body["model"].startswith("cloudflare-ai/"):
                return 429, {"error": "out of neurons"}
            return 200, {"model": body["model"].split("/", 1)[1]}

        with mock.patch.object(omniroute_free, "request", request):
            proof = omniroute_free.guard_proof("http://g", "sk-secret-value", "marble-free", keyed,
                                               omniroute_free.route_probes(keyed))
        self.assertTrue(proof["onlyAllowlisted"])
        self.assertEqual(proof["routes"]["groq"]["status"], 200)
        self.assertEqual(proof["routes"]["groq"]["served"], "openai/gpt-oss-120b")
        self.assertEqual(proof["routes"]["cloudflare-ai"]["status"], 429)
        self.assertTrue(proof["ok"])  # a quota is the provider's answer, not a refusal
        self.assertNotIn("sk-secret-value", json.dumps(proof))

    def test_a_refused_route_fails_the_guard(self):
        def request(url, method="GET", body=None, headers=None, timeout=None, opener=None):
            if url.endswith("/v1/models"):
                return (200, {"data": [{"id": "marble-free"}]}) if headers else (401, None)
            if body["model"] in (omniroute_free.FORBIDDEN_MODEL, "groq/x"):
                return 403, {}
            return 200, {"model": "m"}

        with mock.patch.object(omniroute_free, "request", request):
            proof = omniroute_free.guard_proof("http://g", "k", "marble-free", ["groq/x"],
                                               {"groq": "groq/x"})
        self.assertFalse(proof["ok"])

    def test_a_route_answering_400_fails_the_guard_and_keeps_the_reason(self):
        # Bead home-manager-q1kv.1: a 400 means the route cannot serve the model
        # pick-model.py would hand out, not a quota; the proof keeps the reason.
        def request(url, method="GET", body=None, headers=None, timeout=None, opener=None):
            if url.endswith("/v1/models"):
                return (200, {"data": [{"id": "marble-free"}]}) if headers else (401, None)
            if body["model"] == omniroute_free.FORBIDDEN_MODEL:
                return 403, {}
            if body["model"] == "gemini/g":
                return 400, {"error": {"message": "bad request for sk-secret-value"}}
            return 200, {"model": "m"}

        with mock.patch.object(omniroute_free, "request", request):
            proof = omniroute_free.guard_proof("http://g", "sk-secret-value", "marble-free",
                                               ["gemini/g"], {"gemini": "gemini/g"})
        self.assertFalse(proof["routes"]["gemini"]["ok"])
        self.assertFalse(proof["ok"])
        self.assertIn("bad request", proof["routes"]["gemini"]["error"])
        self.assertNotIn("sk-secret-value", json.dumps(proof))

    def test_a_route_probe_leaves_a_thinking_model_room_to_answer(self):
        # gemini-3-flash-preview spends its first tokens thinking: with
        # max_tokens 8 it returned finish_reason length and no content.
        bodies = {}

        def request(url, method="GET", body=None, headers=None, timeout=None, opener=None):
            if url.endswith("/v1/models"):
                return (200, {"data": [{"id": "marble-free"}]}) if headers else (401, None)
            bodies[body["model"]] = body
            return (403, {}) if body["model"] == omniroute_free.FORBIDDEN_MODEL else \
                (200, {"model": "m"})

        with mock.patch.object(omniroute_free, "request", request):
            omniroute_free.guard_proof("http://g", "k", "marble-free", ["gemini/g"],
                                       {"gemini": "gemini/g"})
        self.assertGreaterEqual(bodies["gemini/g"]["max_tokens"], 128)


class AdminRequests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.reports = Path(self._tmp.name)

    def test_serve_writes_the_actions_last_json_line_and_its_exit(self):
        class Proc:
            returncode = 1
            stdout = "noise\n{\"applied\": true}\n"
            stderr = "omniroute-free: 1 connection(s) failed\n"

        seen = []

        def runner(args, **kwargs):
            seen.append(args)
            return Proc()

        code = omniroute_admin.serve("apply", self.reports, runner)
        self.assertEqual(code, 1)
        report = json.loads((self.reports / "apply.json").read_text())
        self.assertEqual(report["report"], {"applied": True})
        self.assertEqual(report["exit"], 1)
        self.assertIn("--apply", seen[0])
        self.assertIn("--ranking", seen[0])

    def test_request_reads_the_report_the_unit_wrote_after_the_call(self):
        def start(action, timeout):
            self.assertEqual(action, "plan")
            (self.reports / "plan.json").write_text(json.dumps(
                {"started": omniroute_admin.stamp(), "exit": 0, "report": {"plan": {}},
                 "stderr": []}))
            return 0

        code, report, err = omniroute_admin.request("plan", reports=self.reports, start=start)
        self.assertEqual((code, report, err), (0, {"plan": {}}, []))

    def test_a_stale_report_is_no_answer(self):
        (self.reports / "apply.json").write_text(json.dumps(
            {"started": "2000-01-01T00:00:00.000000Z", "exit": 0, "report": {}}))
        code, report, err = omniroute_admin.request(
            "apply", reports=self.reports, start=lambda action, timeout: 1)
        self.assertEqual(code, omniroute_admin.NO_ANSWER)
        self.assertIsNone(report)
        self.assertIn("omniroute-admin@apply.service", err[0])

    def test_the_unit_is_started_over_marbles_own_host_shell(self):
        with mock.patch.object(omniroute_admin.subprocess, "run") as run:
            run.return_value.returncode = 0
            omniroute_admin.start_unit("catalog", 30)
        args = run.call_args.args[0]
        self.assertEqual(args[:2], ["ssh", "host"])
        self.assertEqual(args[2], "systemctl --user start omniroute-admin@catalog.service")

    def test_main_refuses_an_unknown_action(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(omniroute_admin.main(["rm"]), omniroute_admin.EX_CONFIG)
            self.assertEqual(omniroute_admin.main(["serve", "rm"]), omniroute_admin.EX_CONFIG)

    def test_the_steps_ask_the_admin_unit_not_the_applier(self):
        for step in ("apply-ranking.py", "model-catalog.py"):
            text = (ASSETS / "steps" / step).read_text()
            self.assertIn("omniroute_admin.request(", text, step)
            self.assertNotIn("model_catalog.refresh(", text, step)
            self.assertNotIn('"--apply"', text, step)


if __name__ == "__main__":
    unittest.main()
