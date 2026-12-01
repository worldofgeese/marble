"""Zerobyte reaches Mother NAS only through its own SFTP key (bead home-manager-832c.8.10).

Zerobyte's SFTP backend passes IdentityFile and UserKnownHostsFile from the
repository config to ssh, so the host's ~/.ssh (the unrestricted mother key
and fleet-heartbeat-paphos) has no reader in the container. Mounting it there
made a Zerobyte RCE a fleet compromise. The only key is the
zerobyte_mother_ssh_key Podman secret that zerobyte-provisioning.json names.
"""
import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SECRET = "zerobyte_mother_ssh_key"


def zerobyte_section():
    text = (REPO / "openclaw.quadlets").read_text()
    parts = [part for part in re.split(r"^---[ \t]*$", text, flags=re.M)
             if re.search(r"^# FileName=zerobyte$", part, flags=re.M) and "[Container]" in part]
    assert len(parts) == 1, len(parts)
    return parts[0]


class Mounts(unittest.TestCase):
    def test_no_host_ssh_directory_is_mounted(self):
        volumes = re.findall(r"^Volume=([^:\n]+):([^:\n]+)", zerobyte_section(), flags=re.M)
        self.assertTrue(volumes)
        self.assertEqual([v for v in volumes if ".ssh" in v[0] or ".ssh" in v[1]], [])

    def test_mother_key_comes_from_the_secret_the_provisioning_names(self):
        self.assertIn(f"\nSecret={SECRET},type=mount,mode=0400\n", zerobyte_section())
        provisioning = json.loads((REPO / "zerobyte-provisioning.json").read_text())
        sftp = [r["config"] for r in provisioning["repositories"] if r["backend"] == "sftp"]
        self.assertTrue(sftp)
        for config in sftp:
            self.assertEqual(config["privateKey"], f"file://{SECRET}")
            self.assertTrue(config["knownHosts"].strip())


if __name__ == "__main__":
    unittest.main()
