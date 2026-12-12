"""The gateway image floats on :latest without taking the gateway down
(bead home-manager-832c.19).

A gateway start used to queue its image build, and the gateway waited for it.
Each nightly restart then pulled a new :latest and rebuilt from scratch: the
gateway was down for 22 minutes, and Podman stalled while the layers committed.
The image must still follow :latest (owner policy: floating tags, no pins), so
the build runs each night before podman auto-update, while the gateway serves.
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QUADLETS = (REPO / "openclaw.quadlets").read_text()
UNITS = REPO / "systemd" / "user"
DROP_IN = (UNITS / "openclaw-gateway.service.d" / "10-build-not-required.conf").read_text()
AUTO_UPDATE = "".join(p.read_text() for p in sorted((UNITS / "podman-auto-update.service.d").glob("*.conf")))
BUILD_UNIT = "openclaw-docker-openclaw-gateway-build.service"


def part(name):
    for chunk in re.split(r"(?m)^---$", QUADLETS):
        if re.search(rf"(?m)^# FileName={re.escape(name)}$", chunk):
            return chunk
    raise AssertionError(f"openclaw.quadlets has no part {name}")


def values(text, key):
    return " ".join(re.findall(rf"(?m)^{key}=(.*)$", text)).split()


class GatewayBuildTest(unittest.TestCase):
    def test_the_image_follows_the_newest_base(self):
        build = part("openclaw-docker-openclaw-gateway")
        self.assertEqual(values(build, "Pull"), ["newer"])
        containerfile = (REPO / "Containerfile.nix").read_text()
        self.assertRegex(containerfile, r"(?m)^FROM ghcr\.io/openclaw/openclaw:latest$")
        self.assertEqual(values(part("openclaw-gateway"), "AutoUpdate"), ["local"])

    def test_the_night_auto_update_builds_it_first(self):
        self.assertIn(BUILD_UNIT, values(AUTO_UPDATE, "Wants"))
        self.assertIn(BUILD_UNIT, values(AUTO_UPDATE, "After"))
        self.assertNotIn(BUILD_UNIT, values(AUTO_UPDATE, "Requires"))  # a failed build must not stop updates
        self.assertIn("db-logical-backup.service", values(part("openclaw-docker-openclaw-gateway"), "After"))

    def test_a_gateway_start_does_not_queue_the_build(self):
        pulls_in = values(DROP_IN, "Wants") + values(DROP_IN, "Requires") + values(DROP_IN, "BindsTo")
        self.assertNotIn(BUILD_UNIT, pulls_in)
        self.assertIn(BUILD_UNIT, values(DROP_IN, "After"))  # a queued build is still awaited
        # Image=<name>.build would make quadlet add Requires= on the build again.
        self.assertFalse(any(v.endswith(".build") for v in values(part("openclaw-gateway"), "Image")))

    def test_transcoding_gets_only_the_cpu_nothing_else_wants(self):
        self.assertEqual(values(part("tdarr-node"), "CPUWeight"), ["idle"])

    def test_transcoding_keeps_the_images_own_ffmpeg(self):
        # ffmpegVersion makes the image swap its FFmpeg 8 for a download on every
        # fresh container; a failed download leaves no FFmpeg (bead home-manager-zv28.9).
        env = values(part("tdarr-node"), "Environment")
        self.assertEqual([e for e in env if e.startswith("ffmpegVersion=")], [])

    def test_the_image_keeps_one_copy_of_the_nix_store(self):
        # bead home-manager-832c.23: a second `cp -a /nix` layer doubled the
        # bytes each build committed.
        containerfile = (REPO / "Containerfile.nix").read_text()
        steps = re.split(r"(?m)^(?=RUN |COPY |USER |FROM )", containerfile)
        install = [s for s in steps if "nixos.org/nix/install" in s]
        self.assertEqual(len(install), 1)
        self.assertIn("mv /nix/* /opt/nix-seed/", install[0])
        code = "\n".join(line for line in containerfile.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"cp -a /nix\b")
        entrypoint = containerfile.split("<<'ENTRY'", 1)[1]
        self.assertIn("cp -a /opt/nix-seed/. /nix/", entrypoint)

    def test_a_podman_stop_of_socat_is_a_clean_exit(self):
        # bead home-manager-832c.25: socat exits 143 on SIGTERM.
        service = part("socat-proxy").split("[Service]", 1)[1]
        self.assertEqual(values(service, "SuccessExitStatus"), ["143"])

    def test_a_podman_stop_of_joshu_is_a_clean_exit(self):
        # bead home-manager-832c.33: joshu exits 143 on SIGTERM too.
        service = part("joshu").split("[Service]", 1)[1]
        self.assertEqual(values(service, "SuccessExitStatus"), ["143"])
        self.assertEqual(values(service, "Restart"), ["on-failure"])


if __name__ == "__main__":
    unittest.main()
