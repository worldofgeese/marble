"""Tests for the living topology map (15.5). The homelab reflex became the fault
agent (ticket #1107, tests/test_fault_intake.py)."""
import importlib.util
import json
import sys
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

CITY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CITY / "assets"))
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402
from marble_core.domain.fleet_stewardship import maintenance, reconcile  # noqa: E402


def load_fleet_map():
    spec = importlib.util.spec_from_file_location("fleet_map", CITY / "assets" / "fleet-map.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_health_probe():
    spec = importlib.util.spec_from_file_location("health_probe", CITY / "assets" / "health-probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def row(local, state="0A", inode="1"):
    return f"   0: {local} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000     0        0 {inode} 1 0 100 0 0 10 0\n"


class FleetMapTest(unittest.TestCase):
    def test_fleet_map_order_and_markdown_render(self):
        order = tomllib.loads((CITY / "orders" / "fleet-map.toml").read_text())["order"]
        self.assertEqual(order["trigger"], "cooldown")
        self.assertEqual(order["exec"], "assets/fleet-map.py")

        mod = load_fleet_map()
        sample = {
            "generated_at": "2026-12-02T07:20:00+00:00",
            "rigs": ["marble (HQ)", "openclaw-config", "mother-stack"],
            "hosts": {
                "loving-kypris": {"reachable": True, "containers": [{"name": "marble", "status": "Up 2h"}], "error": ""},
                "mother": {
                    "reachable": True,
                    "containers": [{"name": "jellyfin", "status": "Up 3d"}],
                    "compose": [{"name": "docker", "status": "running(12)", "config_files": "/var/services/homes/taohansen/docker/docker-compose.yml"}],
                    "error": "",
                },
                "paphos": {"reachable": True, "hostname": "paphos", "failed_units": [], "error": ""},
            },
            "forgejo_repos": [{"full_name": "kypris/mother-stack", "private": True, "default_branch": "main", "updated_at": ""}],
        }
        md = mod.render_markdown(sample)
        self.assertIn("mother-stack", md)
        self.assertIn("kypris/mother-stack", md)
        self.assertIn("Compose `docker`", md)
        self.assertIn("No failed services listed.", md)
        sample["hosts"]["paphos"]["reachable"] = False
        md = mod.render_markdown(sample)
        self.assertIn("Service state unknown", md)
        self.assertNotIn("healthy", md)
        self.assertNotIn("every running container", md)


class StewardshipTest(unittest.TestCase):
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)

    def test_map_uses_existing_inputs_and_keeps_cloud_dependencies_separate(self) -> None:
        mod = load_fleet_map()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            freshness = root / "passes/p1/freshness/freshness.json"
            freshness.parent.mkdir(parents=True)
            freshness.write_text(json.dumps({"at": self.now.isoformat(),
                "floating": [{"unit": "app.service", "running": "1.0", "candidate": "1.1"}],
                "pending_digests": [{"Unit": "app.service"}],
                "holds": [{"unit": "db", "condition": "met"}]}))
            with mock.patch.object(mod, "OUT_DIR", root), mock.patch.multiple(
                mod, probe_loving_kypris=lambda: {"reachable": True, "containers": []},
                probe_mother=lambda: {"reachable": False, "containers": [], "compose": []},
                probe_paphos=lambda: {"reachable": False, "failed_units": []},
                probe_router=lambda: {"reached": False}, probe_gaps=lambda gaps: gaps,
                probe_rigs=list, probe_forgejo_repos=list,
            ):
                fleet = mod.build_fleet_map()
            view = fleet["stewardship"]
            resources = view["resources"]
            self.assertIn("peer relay", resources["oracle"]["role"])
            self.assertEqual(resources["loving-kypris"]["health"], "unknown")
            self.assertNotIn("m-02877", resources)
            for dep in ("application", "machine", "persistent-volume", "DNS", "certificate"):
                self.assertEqual(resources[f"fly-tuwunel/{dep}"]["coverage"], "unknown")
            self.assertIn("tuwunel-auto-update.sh", mod.render_markdown(fleet))
            update, hold = view["maintenance"]
            self.assertEqual((update["effective"], update["available"], update["upstream"]),
                             ("1.0", "1.1", "unknown"))
            self.assertEqual(update["status"], "deadline unknown")
            self.assertEqual(hold["hold"], "met")

    def test_missing_stale_and_default_online_are_not_health_or_sleep(self) -> None:
        inventory = {"peers": [{"host": "new", "role": "laptop"}, {"host": "other"}]}
        for at, expected in ((None, "unknown"), (self.now, "unknown"),
                             (self.now - timedelta(days=2), "stale")):
            view = reconcile(inventory, {"peers": [{"host": "new", "online": True}]}, at, {}, {}, self.now)
            self.assertEqual(view["resources"]["new"]["coverage"], expected)
            self.assertEqual(view["resources"]["other"]["coverage"], "unknown")
            self.assertEqual(view["maintenance"], [])

    def test_sleep_and_hold_never_erase_a_deadline_or_prove_adoption(self) -> None:
        peer = {"host": "portable", "online": False, "effective_version": "1",
                "maintenance": [{"class": "emergency-security", "hold": "owner",
                                 "available_at": "2026-12-26T00:00:00Z", "pending_reboot": True}]}
        view = reconcile({"peers": [{"host": "portable", "expected_sleep": True}]},
                         {"peers": [peer]}, self.now, {}, {}, self.now)
        self.assertEqual(view["resources"]["portable"]["coverage"], "expected-sleep")
        self.assertEqual(view["resources"]["portable"]["effective"], "1")
        self.assertEqual(view["maintenance"][0]["status"], "overdue")
        self.assertEqual(view["maintenance"][0]["hold"], "owner")

    def test_release_review_needs_dated_evidence_not_the_age_of_the_pass(self) -> None:
        inventory = {"peers": [{"host": "loving-kypris"}]}
        report = {"exact_tags": [{"image": "app:1", "latest": "2",
                                  "skipped": [{"published": "2026-12-01T00:00:00Z"}]}]}
        for at, status in ((None, "deadline unknown"), ("2026-12-02T00:00:00Z", "pending"),
                           ("2026-12-20T00:00:00Z", "overdue")):
            view = reconcile(inventory, {}, None, {}, dict(report, at=at), self.now)
            item, = view["maintenance"]
            self.assertEqual(item["status"], status)
            self.assertEqual(item["effective"], "unknown")  # the pin is not proof

    def test_class_targets_are_separate_from_availability(self) -> None:
        for kind, days in (("emergency-security", 1), ("important-security", 3), ("routine", 7),
                           ("major-migration", 30), ("firmware", 14)):
            item = {"class": kind, "available_at": self.now.isoformat()}
            deadline = self.now + timedelta(days=days)
            self.assertEqual(maintenance(item, self.now)["due_at"], deadline.isoformat())
            self.assertEqual(maintenance(item, deadline + timedelta(seconds=1))["status"], "overdue")
            if days > 7:
                self.assertEqual(maintenance(item, self.now + timedelta(days=8))["status"], "assessment overdue")
        end = self.now + timedelta(days=89)
        self.assertEqual(maintenance({"class": "end-of-support", "support_end": end.isoformat()},
                                     self.now)["status"], "overdue")
        self.assertEqual(maintenance({"class": "routine", "available_at": "bad"}, self.now)["status"],
                         "deadline unknown")


class HealthProbeTest(unittest.TestCase):
    """health-probe.py finds a health check that works in a container (bead home-manager-832c.20)."""

    def setUp(self):
        self.hp = load_health_probe()

    def test_listening_keeps_sockets_a_check_can_reach_wildcard_first(self):
        tcp = HEADER + "".join([
            row("0100007F:07E3", inode="11"),  # 127.0.0.1:2019
            row("00000000:1F90", inode="12"),  # *:8080
            row("0B00007F:AFC9", inode="13"),  # Docker's resolver
            row("0A00580A:0050", inode="14"),  # 10.88.0.10:80, the container's own address
            row("0100007F:1F90", state="01", inode="15"),  # an open connection, not a listener
        ])
        tcp6 = HEADER + row("0" * 32 + ":1A6F", inode="16") + row("0" * 24 + "01000000:0277", inode="17")
        self.assertEqual(self.hp.listening([tcp, tcp6]),
                         [("127.0.0.1", 6767), ("127.0.0.1", 8080), ("127.0.0.1", 2019)])
        self.assertEqual(self.hp.listening([tcp, tcp6], {"11"}), [("127.0.0.1", 2019)])

    def fake(self, answers, calls):
        def run(argv, seconds):
            calls.append(argv)
            return answers(argv)
        return run

    def test_a_probe_is_the_first_command_that_exited_0_in_the_container(self):
        calls = []

        def answers(argv):
            if argv[1] == "inspect":
                return 0, "web 41 bridge \npod-app 42 container:abc \nbare 43 bridge \ngone 0 bridge \n"
            name, rest = argv[2], argv[3:]
            if rest[:2] == ["sh", "-c"]:
                fds = "--- sockets\n/proc/7/fd/:\nlrwx------ 1 root root 64 Dec 11 3 -> socket:[21]\n"
                return {"web": (0, "/usr/bin/python3\n/usr/bin/curl\n" + fds),
                        "pod-app": (0, "/bin/bash\n" + fds),
                        "bare": (127, "")}[name]
            return (0, "") if rest[0] == "curl" else (1, "")

        tables = {
            "41": [HEADER + row("00000000:1F90", inode="20") + row("00000000:D431", inode="22")],
            "42": [HEADER + row("00000000:1F90", inode="20") + row("00000000:22B8", inode="21")],
        }
        result = self.hp.probe_all("podman", ["web", "pod-app", "bare", "gone"], 30,
                                   run=self.fake(answers, calls), read=lambda pid: tables[pid],
                                   ephemeral=(32768, 60999))
        web = result["web"]
        self.assertEqual(web["programs"], ["python3", "curl"])
        self.assertEqual(web["ports"], [8080])  # 54321 is in the ephemeral range
        self.assertEqual(web["probe"], "curl -so /dev/null --max-time 3 http://127.0.0.1:8080/")
        tried = [argv[3:] for argv in calls if argv[2] == "web" and argv[3] != "sh"]
        self.assertEqual(tried[0][:2], ["python3", "-c"])  # python3 first, as a list of arguments
        self.assertEqual(result["pod-app"]["ports"], [8888])  # its own socket, not the pod's 8080
        self.assertEqual(result["pod-app"]["probe"], None)
        self.assertEqual(result["pod-app"]["note"], "1 probe commands failed")
        self.assertEqual(result["bare"]["note"], "no shell in the container")
        self.assertEqual(result["gone"]["note"], "not running")

    def test_the_probe_runs_on_the_hosts_python_alone(self):
        source = (CITY / "assets" / "health-probe.py").read_text()
        imports = {line.split()[1] for line in source.splitlines() if line.startswith("import ")}
        self.assertEqual(imports, {"json", "re", "shlex", "subprocess", "sys", "time"})
        self.assertEqual([line for line in source.splitlines() if line.startswith("from ")], [])
        self.assertNotIn("removeprefix", source)  # mother runs Python 3.8


class FleetMapProbeTest(unittest.TestCase):
    def test_the_host_probes_tell_reachable_from_not(self):
        mod = load_fleet_map()
        mod.PEER = FakeRemotePeer(
            {("paphos", "hostname && systemctl list-units --type=service --state=failed --no-legend --no-pager"):
             CommandResult(0, "paphos\nforgejo.service loaded failed failed Forgejo\n", "")},
            default=CommandResult(124, "", "timeout after 25s", kind="timed_out"))
        self.assertEqual(mod.probe_paphos(), {"reachable": True, "hostname": "paphos",
                                              "failed_units": ["forgejo.service"], "error": ""})
        self.assertEqual(mod.probe_mother()["error"], "timeout after 25s")
        self.assertFalse(mod.probe_loving_kypris()["reachable"])

    def test_gaps_carry_what_each_container_offers_a_health_check(self):
        mod = load_fleet_map()
        found = json.dumps({"web": {"programs": ["curl"], "ports": [8080],
                                    "probe": "curl -so /dev/null http://127.0.0.1:8080/", "note": ""}})
        mod.PEER = FakeRemotePeer(
            {("host", "python3 - podman 40 web"): CommandResult(0, found, "")},
            default=CommandResult(255, "", "ssh: connect to host mother port 22: Connection timed out"))
        gaps = mod.probe_gaps([
            {"host": "loving-kypris", "container": "web", "gap": "missing-healthcheck"},
            {"host": "mother", "container": "plex", "gap": "missing-healthcheck"},
        ])
        self.assertEqual(gaps[0]["probe"], "curl -so /dev/null http://127.0.0.1:8080/")
        self.assertIsNone(gaps[1]["probe"])
        self.assertIn("Connection timed out", gaps[1]["note"])
        self.assertEqual(mod.PEER.calls, [("host", "python3 - podman 40 web"), ("mother", "python3 - docker 40 plex")])
        self.assertEqual(mod.PEER.options[0]["input"], (CITY / "assets" / "health-probe.py").read_text())
        self.assertEqual(mod.PEER.options[0]["timeout"], mod.PROBE_SECONDS + 20)

        md = mod.render_markdown({
            "generated_at": "2026-12-11T21:00:00+00:00", "rigs": [], "forgejo_repos": [],
            "hosts": {"loving-kypris": {"reachable": True, "containers": []},
                      "mother": {"reachable": True, "containers": [], "compose": []},
                      "paphos": {"reachable": True, "failed_units": []}},
            "adoption_gaps": gaps,
        })
        self.assertIn("probe that passed: `curl -so /dev/null http://127.0.0.1:8080/`", md)
        self.assertIn("no working probe: not probed: ssh: connect to host mother", md)


if __name__ == "__main__":
    unittest.main()
