"""Tdarr is the only writer of library media (ADR-0013, bead home-manager-zv28.9).

On 2026-12-11 a bulk conform script wrote library MP4s through `tdarr-node`'s
merged overlay while the host read and deleted the same files through the
overlay's upper directory; 64 of 116 attempts failed. The script is retired
and Tdarr is the only process that writes the NAS video share. These checks
fail when another quadlet or unit mounts `/var/mnt/video` read-write, or when
any file in the repository names the retired script again.
"""
import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SHARE = "/var/mnt/video"
WRITER = "tdarr-node"
# Built from parts so this file does not name the script itself.
RETIRED = "media-conform" + "-v2"
# The system unit that mounts the share itself; it is not a consumer of it.
SHARE_MOUNT_UNIT = "var-mnt-video.mount"
UNIT_SUFFIXES = {".service", ".container", ".socket", ".timer", ".mount", ".automount",
                 ".volume", ".pod", ".kube", ".network", ".build", ".path", ".conf"}


def on_share(path):
    path = path.strip().strip("'\"")
    return path == SHARE or path.startswith(SHARE + "/")


def quadlet_sections(text):
    """Yield (FileName, body) for each section of an openclaw.quadlets bundle."""
    for part in re.split(r"^---[ \t]*$", text, flags=re.M):
        name = re.search(r"^# FileName=(\S+)", part, flags=re.M)
        if name:
            yield name.group(1), part


def writable_share_mounts(body):
    """Return the Volume=/Mount= lines of one quadlet that mount the share read-write."""
    found = []
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("Volume="):
            fields = line[len("Volume="):].split(":")
            if len(fields) >= 2 and on_share(fields[0]):
                options = fields[2].split(",") if len(fields) > 2 else []
                if "ro" not in options:
                    found.append(line)
        elif line.startswith("Mount="):
            fields = [f.strip() for f in line[len("Mount="):].split(",")]
            keys = dict(f.split("=", 1) if "=" in f else (f, "true") for f in fields)
            source = keys.get("source", keys.get("src", ""))
            readonly = any(keys.get(k, "").lower() in ("true", "1", "yes")
                           for k in ("ro", "readonly"))
            if on_share(source) and not readonly:
                found.append(line)
    return found


def writable_unit_lines(text):
    """Return lines of a systemd unit that give the unit write access to the share.

    Any non-comment line that names the share counts, unless it is read-only:
    `BindReadOnlyPaths=`/`ReadOnlyPaths=`, or a podman `-v SRC:DST:ro` style
    argument, or a `--mount` argument with `ro`/`readonly`.
    """
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")) or SHARE not in stripped:
            continue
        if re.match(r"(BindReadOnlyPaths|ReadOnlyPaths)=", stripped):
            continue
        volumes = re.findall(re.escape(SHARE) + r"[^\s:'\"]*:[^\s:'\"]+(?::([^\s'\"]+))?", stripped)
        mounts = re.findall(r"(?:source|src)=" + re.escape(SHARE) + r"[^\s'\"]*", stripped)
        if volumes and all("ro" in opts.split(",") for opts in volumes) and not mounts:
            continue
        if mounts and re.search(r"(?:^|,)(?:ro|readonly)(?:=true)?(?:,|\s|$)", stripped) and not volumes:
            continue
        found.append(stripped)
    return found


def repo_files():
    if (REPO / ".git").exists():
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True,
                             check=True, timeout=120).stdout
        return [REPO / p for p in out.decode().split("\0") if p]
    return [p for p in REPO.rglob("*")
            if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts]


class SingleWriter(unittest.TestCase):
    def test_tdarr_node_is_the_only_quadlet_that_writes_the_share(self):
        sections = dict(quadlet_sections((REPO / "openclaw.quadlets").read_text()))
        self.assertIn(WRITER, sections)
        self.assertTrue(writable_share_mounts(sections[WRITER]),
                        "tdarr-node no longer mounts the share; update ADR-0013 and this test")
        others = {name: lines for name, body in sections.items() if name != WRITER
                  for lines in [writable_share_mounts(body)] if lines}
        self.assertEqual(others, {}, "only tdarr-node may mount /var/mnt/video read-write")

    def test_no_unit_writes_the_share(self):
        found = {}
        for path in sorted((REPO / "systemd").rglob("*")):
            if not path.is_file() or path.suffix not in UNIT_SUFFIXES:
                continue
            if path.name == SHARE_MOUNT_UNIT:
                continue
            lines = writable_unit_lines(path.read_text(errors="replace"))
            if lines:
                found[str(path.relative_to(REPO))] = lines
        self.assertEqual(found, {}, "only tdarr-node may mount /var/mnt/video read-write")

    def test_no_file_names_the_retired_script(self):
        needle = RETIRED.encode()
        named = [str(p.relative_to(REPO)) for p in repo_files()
                 if p.is_file() and not p.is_symlink() and needle in p.read_bytes()]
        self.assertEqual(named, [], f"{RETIRED} is retired (ADR-0013)")


class Detection(unittest.TestCase):
    """The checks above catch the mount forms they claim to catch."""

    def test_quadlet_volume_and_mount_forms(self):
        self.assertTrue(writable_share_mounts("Volume=/var/mnt/video:/media\n"))
        self.assertTrue(writable_share_mounts("Volume=/var/mnt/video/movies:/m:z\n"))
        self.assertTrue(writable_share_mounts(
            "Mount=type=bind,source=/var/mnt/video,destination=/media\n"))
        self.assertFalse(writable_share_mounts("Volume=/var/mnt/video:/media:ro,z\n"))
        self.assertFalse(writable_share_mounts(
            "Mount=type=bind,src=/var/mnt/video,dst=/media,ro=true\n"))
        self.assertFalse(writable_share_mounts(
            "Mount=type=bind,source=/var/mnt/video,destination=/media,readonly\n"))
        self.assertFalse(writable_share_mounts("Volume=/var/mnt/videos:/media\n"))

    def test_unit_forms(self):
        self.assertTrue(writable_unit_lines(
            "ExecStart=podman run -v /var/mnt/video:/media img\n"))
        self.assertTrue(writable_unit_lines("ReadWritePaths=/var/mnt/video\n"))
        self.assertTrue(writable_unit_lines("BindPaths=/var/mnt/video:/media\n"))
        self.assertTrue(writable_unit_lines("ExecStart=/usr/bin/python3 x.py /var/mnt/video\n"))
        self.assertFalse(writable_unit_lines(
            "ExecStart=podman run -v /var/mnt/video:/media:ro img\n"))
        self.assertFalse(writable_unit_lines("BindReadOnlyPaths=/var/mnt/video:/media\n"))
        self.assertFalse(writable_unit_lines("# podman run -v /var/mnt/video:/media\n"))

    def test_the_writer_section_is_found(self):
        bundle = ("# FileName=a\n[Container]\nVolume=/var/mnt/video:/media\n---\n"
                  "# FileName=tdarr-node\n[Container]\nVolume=/var/mnt/video:/media\n")
        sections = dict(quadlet_sections(bundle))
        self.assertEqual(sorted(sections), ["a", "tdarr-node"])
        self.assertTrue(writable_share_mounts(sections["a"]))


if __name__ == "__main__":
    unittest.main()
