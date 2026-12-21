"""The marble container mounts one inference credential (bead home-manager-832c.10.23).

A state check (ADR-0015 step 4): Marble's provider table and wrapper files
against the real bundle and units. The raw provider keys and the dashboard
password mount only into the omniroute-admin@ oneshot, which Marble starts over
her host shell to re-rank the combo, keep the key's models and refresh the
catalog. Moved from marble/city/tests/test_omniroute_gateway_only.py.
"""
import importlib.util
import re
import sys
import unittest

from state_checkout import CITY, MARBLE, STATE

ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("omniroute_free_gw_state", ASSETS / "omniroute-free.py")
omniroute_free = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omniroute_free)

DEFS = omniroute_free.read_defs()
ADMIN_UNIT = STATE / "systemd" / "user" / "omniroute-admin@.service"
INFERENCE = "factory_omniroute_api_key"
# Every credential that is not the pass's own inference key.
RAW = sorted({conn[key] for conn in DEFS["connections"]
              for key in ("secret", "account_secret") if conn.get(key)}
             | {omniroute_free.PASSWORD_SECRET})


def marble_section():
    text = (STATE / "openclaw.quadlets").read_text()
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
            self.assertTrue((MARBLE / name).is_file())

    def test_ssh_config_names_where_the_host_forced_command_lives(self):
        # home-manager-832c.12.21: a review read ~/.ssh/authorized_keys, found no
        # command=, and reported the forced command missing; it lives in
        # authorized_keys.d/marble and is the logging-only host/host-shell.sh.
        comment = (MARBLE / "ssh_config").read_text().split("\nHost ", 1)[0]
        self.assertIn("~/.ssh/authorized_keys.d/marble", comment)
        self.assertIn("host/host-shell.sh", comment)
        self.assertIn("journalctl -t marble -g '^ssh: '", comment)
        shell = (STATE / "host" / "host-shell.sh").read_text()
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
        entrypoint = (MARBLE / "entrypoint.sh").read_text()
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


if __name__ == "__main__":
    unittest.main()
