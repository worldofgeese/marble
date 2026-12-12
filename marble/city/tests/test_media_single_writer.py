"""Tdarr is the only writer of library media (ADR-0013, bead home-manager-zv28.9).

On 2026-12-11 a bulk conform script wrote library MP4s through `tdarr-node`'s
merged overlay while the host read and deleted the same files through the
overlay's upper directory; 64 of 116 attempts failed. The script is retired
and Tdarr is the only process that writes the NAS video share. These checks
fail when another quadlet or unit mounts `/var/mnt/video` (or `/mnt/video`, or
a parent of it) read-write, or when
any file in the repository names the retired script again.
"""
import posixpath
import re
import subprocess
import unittest
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[3]
SHARE = "/var/mnt/video"
WRITER = "tdarr-node"
# Built from parts so this file does not name the script itself.
RETIRED = re.compile(("media" + r"[-_]conform[-_]v2").encode())
# The system unit that mounts the share itself; it is not a consumer of it.
SHARE_MOUNT_UNIT = "var-mnt-video.mount"
UNIT_SUFFIXES = {".service", ".container", ".socket", ".timer", ".mount", ".automount",
                 ".volume", ".pod", ".kube", ".network", ".build", ".path", ".conf"}


def on_share(path):
    """True when a mount of `path` exposes the share: the share, a path in it, or an ancestor.

    On Fedora CoreOS `/mnt` is a symlink to `var/mnt`, so `/mnt/video` is the share.
    """
    path = path.strip().strip("'\"")
    if not path.startswith("/"):
        return False
    path = posixpath.normpath(path)
    if path == "/mnt" or path.startswith("/mnt/"):
        path = "/var" + path
    path, share = PurePosixPath(path), PurePosixPath(SHARE)
    return path == share or share in path.parents or path in share.parents


def quadlet_sections(text):
    """Yield (FileName, body) for each section of an openclaw.quadlets bundle."""
    for part in re.split(r"^---[ \t]*$", text, flags=re.M):
        name = re.search(r"^# FileName=(\S+)", part, flags=re.M)
        if name:
            yield name.group(1), part


def volume_spec(spec):
    """(source, read-only) of a `SRC:DST[:OPTS]` volume, or None without a destination."""
    fields = spec.split(":")
    if len(fields) < 2:
        return None
    return fields[0], len(fields) > 2 and "ro" in fields[2].split(",")


def mount_spec(spec):
    """(source, read-only) of a `type=bind,src=...,ro` mount."""
    keys = dict(f.split("=", 1) if "=" in f else (f, "true")
                for f in (f.strip() for f in spec.split(",")) if f)
    source = keys.get("source", keys.get("src", ""))
    readonly = any(keys.get(k, "").lower() in ("true", "1", "yes") for k in ("ro", "readonly"))
    return source, readonly


def mounts_in_line(line):
    """Yield (source, read-only) for each mount or path that one config line names.

    `Volume=` and `Mount=` values, and `-v`/`--volume`/`--mount` arguments anywhere
    (`PodmanArgs=`, `ExecStart=`), are mounts with their own read-only flag. Any other
    absolute path, such as `Device=` in a `.volume` section or `ReadWritePaths=`,
    counts as a writable mount.
    """
    key, sep, value = line.partition("=")
    if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", key):
        key, value = "", line
    if key == "Volume":
        yield volume_spec(value)
        return
    if key == "Mount":
        yield mount_spec(value)
        return
    tokens = [t for t in re.split(r"[\s'\"]+", value) if t]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if token in ("-v", "--volume"):
            yield volume_spec(nxt)
            i += 2
        elif token.startswith("--volume="):
            yield volume_spec(token[len("--volume="):])
            i += 1
        elif token == "--mount":
            yield mount_spec(nxt)
            i += 2
        elif token.startswith("--mount="):
            yield mount_spec(token[len("--mount="):])
            i += 1
        else:
            # A bare `/` is too often not a path (`ram / 4`); `Volume=/:/x` is still caught.
            for path in re.findall(r"(?:^|(?<=[:=,]))(/[^:=,]+)", token):
                yield path, False
            i += 1


def writable_share_lines(text):
    """Return the lines of a quadlet section or systemd unit that mount the share read-write.

    Every non-comment line is checked, and read-only is decided per mount: a line with
    one read-only and one writable mount of the share counts. `BindReadOnlyPaths=` and
    `ReadOnlyPaths=` lines are read-only. A `.volume` with `Device=` on the share counts
    as writable; mount the share with a read-only `Volume=` instead.
    """
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if re.match(r"(BindReadOnlyPaths|ReadOnlyPaths)=", stripped):
            continue
        if any(m and on_share(m[0]) and not m[1] for m in mounts_in_line(stripped)):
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
        self.assertTrue(writable_share_lines(sections[WRITER]),
                        "tdarr-node no longer mounts the share; update ADR-0013 and this test")
        others = {name: lines for name, body in sections.items() if name != WRITER
                  for lines in [writable_share_lines(body)] if lines}
        self.assertEqual(others, {}, "only tdarr-node may mount /var/mnt/video read-write")

    def test_no_unit_writes_the_share(self):
        found = {}
        for path in sorted((REPO / "systemd").rglob("*")):
            if not path.is_file() or path.suffix not in UNIT_SUFFIXES:
                continue
            if path.name == SHARE_MOUNT_UNIT:
                continue
            lines = writable_share_lines(path.read_text(errors="replace"))
            if lines:
                found[str(path.relative_to(REPO))] = lines
        self.assertEqual(found, {}, "only tdarr-node may mount /var/mnt/video read-write")

    def test_no_file_names_the_retired_script(self):
        named = [str(p.relative_to(REPO)) for p in repo_files()
                 if p.is_file() and not p.is_symlink() and RETIRED.search(p.read_bytes())]
        self.assertEqual(named, [], "the bulk conform script is retired (ADR-0013)")


class Detection(unittest.TestCase):
    """The checks above catch the mount forms they claim to catch."""

    def test_quadlet_volume_and_mount_forms(self):
        self.assertTrue(writable_share_lines("Volume=/var/mnt/video:/media\n"))
        self.assertTrue(writable_share_lines("Volume=/var/mnt/video/movies:/m:z\n"))
        self.assertTrue(writable_share_lines(
            "Mount=type=bind,source=/var/mnt/video,destination=/media\n"))
        self.assertFalse(writable_share_lines("Volume=/var/mnt/video:/media:ro,z\n"))
        self.assertFalse(writable_share_lines(
            "Mount=type=bind,src=/var/mnt/video,dst=/media,ro=true\n"))
        self.assertFalse(writable_share_lines(
            "Mount=type=bind,source=/var/mnt/video,destination=/media,readonly\n"))
        self.assertFalse(writable_share_lines("Volume=/var/mnt/videos:/media\n"))

    def test_unit_forms(self):
        self.assertTrue(writable_share_lines(
            "ExecStart=podman run -v /var/mnt/video:/media img\n"))
        self.assertTrue(writable_share_lines("ReadWritePaths=/var/mnt/video\n"))
        self.assertTrue(writable_share_lines("BindPaths=/var/mnt/video:/media\n"))
        self.assertTrue(writable_share_lines("ExecStart=/usr/bin/python3 x.py /var/mnt/video\n"))
        self.assertFalse(writable_share_lines(
            "ExecStart=podman run -v /var/mnt/video:/media:ro img\n"))
        self.assertFalse(writable_share_lines("BindReadOnlyPaths=/var/mnt/video:/media\n"))
        self.assertFalse(writable_share_lines("# podman run -v /var/mnt/video:/media\n"))

    def test_mnt_alias_and_ancestors_are_the_share(self):
        self.assertTrue(writable_share_lines("Volume=/mnt/video:/media\n"))
        self.assertTrue(writable_share_lines("Volume=/var/mnt:/x\n"))
        self.assertTrue(writable_share_lines("ExecStart=podman run -v /var/mnt:/x img\n"))
        self.assertFalse(writable_share_lines("Volume=/var/mnt:/x:ro\n"))
        self.assertFalse(writable_share_lines("Volume=/var/home/me/data:/data\n"))
        self.assertFalse(writable_share_lines("Volume=data:/data\n"))
        self.assertTrue(writable_share_lines("Volume=/:/host\n"))
        self.assertFalse(writable_share_lines("zram-size = min(ram / 4, 8192)\n"))

    def test_every_quadlet_line_is_checked(self):
        self.assertTrue(writable_share_lines("PodmanArgs=-v /var/mnt/video:/media\n"))
        self.assertTrue(writable_share_lines(
            "PodmanArgs=--mount type=bind,src=/var/mnt/video,dst=/media\n"))
        self.assertTrue(writable_share_lines("[Volume]\nType=none\nDevice=/var/mnt/video\n"))
        self.assertFalse(writable_share_lines("PodmanArgs=-v /var/mnt/video:/media:ro\n"))

    def test_read_only_is_decided_per_mount(self):
        self.assertTrue(writable_share_lines(
            "ExecStart=podman run --mount type=bind,src=/var/mnt/video,dst=/m "
            "--mount type=bind,src=/x,dst=/x,ro img\n"))
        self.assertTrue(writable_share_lines(
            "ExecStart=podman run -v /var/mnt/video:/m -v /x:/x:ro img\n"))
        self.assertFalse(writable_share_lines(
            "ExecStart=podman run --mount type=bind,src=/var/mnt/video,dst=/m,ro "
            "-v /x:/x img\n"))

    def test_retired_script_names(self):
        for sep, prefix in (("-", ""), ("_", "fleet-maintenance/"), ("_", "test_")):
            name = prefix + "media" + sep + "conform" + sep + "v2.py"
            self.assertTrue(RETIRED.search(name.encode()), name)
        self.assertFalse(RETIRED.search(b"media-conform-runner"))

    def test_the_writer_section_is_found(self):
        bundle = ("# FileName=a\n[Container]\nVolume=/var/mnt/video:/media\n---\n"
                  "# FileName=tdarr-node\n[Container]\nVolume=/var/mnt/video:/media\n")
        sections = dict(quadlet_sections(bundle))
        self.assertEqual(sorted(sections), ["a", "tdarr-node"])
        self.assertTrue(writable_share_lines(sections["a"]))


if __name__ == "__main__":
    unittest.main()
