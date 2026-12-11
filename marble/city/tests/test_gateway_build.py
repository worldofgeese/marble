"""The gateway image builds only on purpose (bead home-manager-832c.19).

A gateway start used to queue its image build, and the build pulled a newer
:latest base. Each nightly restart then rebuilt from scratch: an unplanned
upgrade, the gateway down for 22 minutes, and Podman stalled while the layers
committed. Transcoding held the CPUs at the same time and stretched the build.
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QUADLETS = (REPO / "openclaw.quadlets").read_text()
DROP_IN = (REPO / "systemd/user/openclaw-gateway.service.d/10-build-not-required.conf").read_text()
BUILD_UNIT = "openclaw-docker-openclaw-gateway-build.service"


def part(name):
    for chunk in re.split(r"(?m)^---$", QUADLETS):
        if re.search(rf"(?m)^# FileName={re.escape(name)}$", chunk):
            return chunk
    raise AssertionError(f"openclaw.quadlets has no part {name}")


def values(text, key):
    return re.findall(rf"(?m)^{key}=(.*)$", text)


class GatewayBuildTest(unittest.TestCase):
    def test_a_gateway_start_does_not_queue_the_build(self):
        pulls_in = values(DROP_IN, "Wants") + values(DROP_IN, "Requires") + values(DROP_IN, "BindsTo")
        self.assertNotIn(BUILD_UNIT, " ".join(pulls_in))
        self.assertIn(BUILD_UNIT, values(DROP_IN, "After"))  # a queued build is still awaited
        # Image=<name>.build would make quadlet add Requires= on the build again.
        self.assertFalse(any(v.endswith(".build") for v in values(part("openclaw-gateway"), "Image")))

    def test_the_build_never_fetches_a_newer_base(self):
        self.assertEqual(values(part("openclaw-docker-openclaw-gateway"), "Pull"), ["missing"])

    def test_transcoding_gets_only_the_cpu_nothing_else_wants(self):
        self.assertEqual(values(part("tdarr-node"), "CPUWeight"), ["idle"])


if __name__ == "__main__":
    unittest.main()
