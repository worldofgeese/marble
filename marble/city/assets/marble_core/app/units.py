"""The units a checkout of the stack defines, read from its files.

Which units the Quadlet bundle and systemd/user define, what files each reads,
how each may be acted on (timer, oneshot, service) and which a change must
restart. steps/deploy.py acts on these answers; backup_gate.py and classify
read unit_map() without loading the deploy step (architecture review
candidates 3 and 12). File reads only: no git, no systemctl.
"""
from __future__ import annotations
import re
from pathlib import Path

from marble_core.adapters.state_repo import LOCATION as STATE_REPO
from marble_core.domain import quadlet

STACK_NAME = STATE_REPO.stack_name
# The host's pinned copy of the stack: ~/.local/share/openclaw-host/<current or sha>/.
PIN_NAME = "openclaw-host"


def host_units(paths):
    """The change's systemd user units that the host copies into place."""
    return sorted(p for p in paths if p.startswith("systemd/user/"))


# The Quadlet bundle names each unit after its # FileName= line and its
# [Section], exactly as podman quadlet install does (see quadlet-drift.py).
BUNDLE = "openclaw.quadlets"
QUADLET_SUFFIXES = {"quadlets", "container", "volume", "network", "timer", "build", "image", "pod", "kube"}
QUADLET_UNITS = quadlet.UNIT_SUFFIXES
# A unit's text names the stack's files through these directives; a Volume= or
# Mount= host source is a file or a directory the container reads in place.
UNIT_REF = re.compile(r"^(Volume|Mount|EnvironmentFile|SeccompProfile|ExecStartPre|ExecStartPost|"
                      r"ExecStart|WorkingDirectory|ReadOnlyPaths|ReadWritePaths)[ \t]*=[ \t]*(.*)$", re.M)


def _quadlet_kind(text):
    """The Quadlet section a bundle part defines (Container, Build, ...), or None
    when the text has none, as a systemd user unit has."""
    return next((k for k in re.findall(r"^\[(\w+)\]", text, flags=re.M)
                 if k.lower() in QUADLET_UNITS), None)


def _quadlet_units(quadlet_dir):
    """(unit name, text) for every unit the Quadlet bundle in quadlet_dir defines."""
    root = Path(quadlet_dir)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if not path.is_file() or path.suffix.lstrip(".") not in QUADLET_SUFFIXES:
            continue
        text = path.read_text(errors="replace")
        if path.name != BUNDLE:
            unit = QUADLET_UNITS.get(path.suffix.lstrip("."))
            if unit:
                yield path.name.removesuffix(path.suffix) + unit, text
            continue
        yield from quadlet.units(text)


def _systemd_units(unit_dir):
    """(unit name, text) for every systemd user unit, each drop-in appended to
    the unit it belongs to. An instance template (name@.service) has no unit to
    act on without an instance, so it is left out, and so is a type-wide
    drop-in directory (service.d/, ticket #1105): it belongs to every service
    and names none."""
    texts = {}
    root = Path(unit_dir)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if path.is_file():
            names = [path.name]
        elif path.is_dir() and path.name.endswith(".d"):
            names = [path.name.removesuffix(".d")]
        else:
            continue
        if any("@" in name or "." not in name for name in names):
            continue
        for name in names:
            parts = [path] if path.is_file() else sorted(p for p in path.iterdir() if p.is_file())
            texts.setdefault(name, []).extend(p.read_text(errors="replace") for p in parts)
    for name in sorted(texts):
        yield name, "\n".join(texts[name])


def _unit_texts(quadlet_dir, unit_dir):
    """unit name -> the text of its Quadlet section and its systemd unit file."""
    texts = {}
    for unit, text in list(_quadlet_units(quadlet_dir)) + list(_systemd_units(unit_dir)):
        texts.setdefault(unit, []).append(text)
    return {unit: "\n".join(parts) for unit, parts in sorted(texts.items())}


def _in_stack(value):
    """The path inside the stack that a unit's file name points at, or None.

    Units name host files absolutely (/var/home/..., /home/..., %h/...), while a
    change's paths are relative to the repository that the live checkout holds
    under STACK_NAME (openclaw-config). The remainder after that directory name
    is the changed path, so calendar/radicale-config maps to the unit whose
    Volume= names ~/openclaw-config/calendar/radicale-config. The name of the
    copy being read does not count: a pass worktree is named after
    its bead. A pinned path, ~/.local/share/openclaw-host/<current or sha>/x,
    is the stack path x.
    """
    value = value.strip().strip("\"'")
    value = value.replace("%h", "~").replace("${HOME}", "~")
    if not (value.startswith("/") or value.startswith("~/")):
        return None
    parts = [p for p in value.split("/") if p not in ("", ".", "~")]
    for i, part in enumerate(parts):
        if part == STACK_NAME:
            return "/".join(parts[i + 1:]) or None
        if part == PIN_NAME:
            return "/".join(parts[i + 2:]) or None
    return None


def _stack_refs(text):
    """(directive, stack path) for each stack file a unit's text reads: a Volume=
    or Mount= host source, an EnvironmentFile= or SeccompProfile=, and an
    absolute path in ExecStart*."""
    for key, value in UNIT_REF.findall(text):
        if key == "Volume":
            candidates = [value.split(":", 1)[0]]
        elif key == "Mount":
            fields = dict((f.split("=", 1) + [""])[:2] for f in value.split(",") if "=" in f)
            candidates = [fields.get("source") or fields.get("src") or ""]
        else:
            candidates = [value] + re.findall(r"[^\s'\"]+", value)
        for candidate in candidates:
            rel = _in_stack(candidate.lstrip("-"))
            # A whole ExecStart= value is a command line, so cut its arguments:
            # only the word that names a file is a path inside the stack.
            if rel and not re.search(r"\s", rel):
                yield key, rel


def _references(text):
    """The stack files a unit's text reads, whichever directive names them."""
    return {rel for _, rel in _stack_refs(text)}


def _directive(text, key):
    """The value of a unit's last Key= line, or None when it has none."""
    return quadlet.directive(text, key)


def _unit_of_path(path):
    """The systemd user unit a changed path defines, or None. A drop-in
    (foo.service.d/x.conf) belongs to its unit; an instance template has none."""
    name = path.removeprefix("systemd/user/").split("/")[0].removesuffix(".d")
    if "@" in name or not name.endswith((".service", ".timer", ".socket")):
        return None
    return name


def _reading_map(paths, *, quadlet_dir, unit_dir, stack_root):
    """Why each unit is on the list: unit -> the changed files it reads.

    Every unit is read from the checkout at the pushed commit, never from a hand
    list. A changed unit or Quadlet definition file counts as read by the unit it
    defines; the bundle itself is not, because a section of the bundle cannot be
    told from its paths alone (its change's named units are restarted instead).

    Requires= and After= do not cascade: a unit that depends on an affected unit
    is not itself restarted. The bundle and the host units already keep the
    restartable pairs explicit (calino.service Wants=/After=radicale.service, and
    a change names the units it needs); cascading would restart most of the stack
    from one shared.env change for no evidence that order needs it.
    """
    reasons = {}
    for unit, text in _unit_texts(quadlet_dir, unit_dir).items():
        refs = _references(text)
        hits = [p for p in paths if any(p == r or p.startswith(r + "/") for r in refs)]
        if hits:
            reasons.setdefault(unit, []).extend(hits)
    for path in paths:
        if path.startswith("systemd/user/"):
            unit = _unit_of_path(path)
        elif path != BUNDLE and Path(path).suffix.lstrip(".") in QUADLET_SUFFIXES:
            suffix = QUADLET_UNITS.get(Path(path).suffix.lstrip("."))
            unit = Path(path).name.removesuffix(Path(path).suffix) + suffix if suffix else None
        else:
            unit = None
        if unit:
            reasons.setdefault(unit, []).append(path)
    return {unit: sorted(set(hits)) for unit, hits in sorted(reasons.items())}


def units_reading(paths, *, stack_root, quadlet_dir=None, unit_dir=None):
    """The units that read a changed file, sorted and deterministic.

    A bind-mounted config file, an environment file, a seccomp profile, a script
    a unit starts, or a changed unit file itself all put that unit here: the
    deploy restarts it, so the check sees the new file and not the old process
    (a Radicale config-only change once reported "applied" and crash-looped
    later, ticket home-manager-832c.5.2). Reads the checkout only: file reads,
    no systemctl. Defaults are stack_root's bundle and systemd/user.
    """
    root = Path(stack_root)
    return sorted(_reading_map(list(paths), quadlet_dir=Path(quadlet_dir or root),
                               unit_dir=Path(unit_dir or root / "systemd" / "user"),
                               stack_root=root))


# Timers the host's systemd ships (/usr/lib/systemd/user) that the repo only
# adds drop-ins to, so their .timer has no text here. A drop-in change to
# podman-auto-update.service must not restart it: that runs podman auto-update
# on the spot, outside its window and before the backups (bead
# home-manager-832c.8.8.1).
VENDOR_TIMERS = frozenset({"podman-auto-update.timer"})


def unit_kinds(units, *, quadlet_dir, unit_dir):
    """How each unit may be acted on, read from the unit text and files.

    "timer": a .timer, or a unit with a matching .timer, in the repo or among
    the host's VENDOR_TIMERS. It is never restarted
    or started: the reload keeps its schedule, and starting it would run backup
    or rebuild work on the spot. "oneshot": Type=oneshot, or a quadlet .build
    unit (-build.service). It is started once, never restarted, because a
    restart of a finished oneshot re-runs the work. "service": restarted.
    """
    texts = _unit_texts(quadlet_dir, unit_dir)
    timers = {unit for unit in texts if unit.endswith(".timer")} | VENDOR_TIMERS
    kinds = {}
    for unit in units:
        base = unit.removesuffix(".timer").removesuffix(".service")
        if unit.endswith(".timer") or f"{base}.timer" in timers:
            kinds[unit] = "timer"
        elif unit.endswith("-build.service") or re.search(r"^Type=oneshot$", texts.get(unit, ""), re.M):
            kinds[unit] = "oneshot"
        else:
            kinds[unit] = "service"
    return kinds


def unit_map(*, stack_root, quadlet_dir=None, unit_dir=None):
    """Every unit the checkout defines, with the facts a plan may not guess.

    classify names units and files, so this map is its only source of those
    names (ticket home-manager-832c.5.7: pass ma-piu11 named calendar units
    that do not exist). One entry for each unit the bundle and systemd/user
    define, read with the same parser as units_reading:

    - section: the Quadlet section that defines it (Container, Build, ...), or
      null for a systemd user unit, which has none;
    - image: its Image=, or a [Build] unit's ImageTag=, or null;
    - auto_update: its AutoUpdate= setting, or null;
    - files: the host files it reads, as paths from the stack root;
    - environment_files: the EnvironmentFile= paths among them;
    - health_cmd: whether it has a HealthCmd=;
    - type: its Type=, or null;
    - timer: whether a .timer runs it, so the deploy leaves it on its schedule.

    Defaults are stack_root's bundle and systemd/user, as units_reading.
    """
    root = Path(stack_root)
    qdir = Path(quadlet_dir or root)
    udir = Path(unit_dir or root / "systemd" / "user")
    texts = _unit_texts(qdir, udir)
    kinds = unit_kinds(list(texts), quadlet_dir=qdir, unit_dir=udir)
    units = {}
    for unit, text in texts.items():
        refs = list(_stack_refs(text))
        units[unit] = {
            "section": _quadlet_kind(text),
            "image": _directive(text, "Image") or _directive(text, "ImageTag"),
            "auto_update": _directive(text, "AutoUpdate"),
            "files": sorted({rel for key, rel in refs if key != "EnvironmentFile"}),
            "environment_files": sorted({rel for key, rel in refs if key == "EnvironmentFile"}),
            "health_cmd": _directive(text, "HealthCmd") is not None,
            "type": _directive(text, "Type"),
            "timer": kinds[unit] == "timer",
        }
    return units


def restart_units(paths, units, *, stack_root, quadlet_dir=None, unit_dir=None):
    """The units to act on after a deploy: every unit that reads a changed file,
    plus the change's named units when the change touched the Quadlet bundle or
    a systemd user unit (the earlier rule, kept). A change to the city or the
    docs alone restarts nothing: marble.service runs this step."""
    reading = units_reading(paths, quadlet_dir=quadlet_dir, unit_dir=unit_dir, stack_root=stack_root)
    if units and (BUNDLE in paths or host_units(paths)):
        reading += [u for u in units if u not in reading]
    return sorted(reading)
