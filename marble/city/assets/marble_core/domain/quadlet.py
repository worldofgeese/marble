"""The Quadlet bundle and image references, read one way everywhere.

`openclaw.quadlets` holds many units. Parts are split by `---` lines and each
is named by its `# FileName=` line. An image reference is
`[registry/]path[:tag][@digest]`; a registry port (`registry:5000/app`) is not
a tag. Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations
import re
from dataclasses import dataclass

BUNDLE = "openclaw.quadlets"
SECTION_BREAK = re.compile(r"^---[ \t]*\r?$", re.M)
FILENAME = re.compile(r"^# FileName=(\S+?)\r?$", re.M)
KIND = re.compile(r"^\[(\w+)\]", re.M)
# A Quadlet section and the suffix podman quadlet install gives its systemd unit.
UNIT_SUFFIXES = {"container": ".service", "volume": "-volume.service", "network": "-network.service",
                 "build": "-build.service", "image": "-image.service", "pod": "-pod.service",
                 "kube": "-kube.service", "timer": ".timer"}
# The sections that make a part a Quadlet unit.
KINDS = frozenset(UNIT_SUFFIXES)


def parts(text: str | None) -> list[str]:
    """The bundle's parts, in order, as the `---` lines split them."""
    return SECTION_BREAK.split(text or "")


def file_name(part: str) -> str | None:
    """The part's `# FileName=` value, or None when it has none."""
    m = FILENAME.search(part or "")
    return m.group(1) if m else None


def kind(part: str) -> str | None:
    """The part's first Quadlet section ([Container], [Build], ...), lowercased."""
    return next((k.lower() for k in KIND.findall(part or "") if k.lower() in KINDS), None)


def sections(text: str | None, *, bundle: bool = True, name: str = "") -> dict[str, str]:
    """Section name -> its text.
    In the Quadlet bundle a section is a part between `---` lines, named by its
    `# FileName=` line and its first Quadlet section ([Container], [Build], ...), as the file
    podman quadlet install writes (`foundryvtt.container`), so a .container and a
    .build that share a FileName stay apart. A part with no FileName is named
    `name`. Any other file is one section named `name`.
    """
    if not bundle:
        return {name: text or ""}
    found: dict[str, str] = {}
    for part in parts(text):
        named, k = file_name(part), kind(part)
        key = named + (f".{k}" if k else "") if named else name
        found[key] = found[key] + "\n" + part if key in found else part
    return found


def units(text: str | None) -> list[tuple[str, str]]:
    """(systemd unit name, part) for each bundle part with a FileName and a
    Quadlet section, in order: `a` with [Container] is a.service, with
    [Build] a-build.service, as podman quadlet install names them."""
    found = []
    for part in parts(text):
        named, k = file_name(part), kind(part)
        if named and k:
            found.append((named + UNIT_SUFFIXES[k], part))
    return found


def directives(part: str, key: str) -> list[str]:
    """The values of every `Key=` line in a part, stripped, in order."""
    return [v.strip() for v in re.findall(rf"^{re.escape(key)}[ \t]*=[ \t]*(.*?)\r?$", part or "", re.M)]


def directive(part: str, key: str) -> str | None:
    """The value of a part's last `Key=` line, or None when it has none or it is empty."""
    values = directives(part, key)
    return (values[-1] or None) if values else None


@dataclass(frozen=True)
class ImageRef:
    """One image reference, split once."""
    raw: str
    base: str
    tag: str
    digest: str

    @classmethod
    def parse(cls, image: object) -> "ImageRef":
        raw = str(image or "").strip()
        name, _, digest = raw.partition("@")
        last = name.rsplit("/", 1)[-1]
        base, tag = (name.rsplit(":", 1) if ":" in last else (name, ""))
        return cls(raw, base, tag, digest)

    @property
    def tag_or_latest(self) -> str:
        """The tag podman pulls: `latest` when the reference names none."""
        return self.tag or "latest"

    @property
    def is_local(self) -> bool:
        """Built on this host, not pulled: `localhost/...`, a name with no
        registry part (`app`, `x.build`) or a first part that is not a host
        name (`marble/app`). Podman cannot registry-update these."""
        if not self.base:
            return False
        first, slash, _ = self.base.partition("/")
        return first == "localhost" or not slash or ("." not in first and ":" not in first)
