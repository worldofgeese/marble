"""The limits a pass runs under, and which of them were widened (ADR-0006).

The Report promises "every limit the factory widened". A constant cannot back
that promise: `snapshot()` reads the knobs a pass could widen from the city it
runs in, and `widened()` compares them with the declared defaults below. A knob
whose default is not knowable from inside the pass is recorded and reported as
not compared, never guessed.
"""
import tomllib
from pathlib import Path

# knob -> (declared default, which way widens it)
#
# "up" widens by raising the value; "down" widens by lowering it (a shorter
# interval or timeout lets more work through). Every default here is quoted
# from the comment in `city.toml` that records why the city moved away from it.
DECLARED = {
    # city.toml: "At the default budget of 4 that one hog evicted the whole
    # rotation", and 8 slots let the sweep run beside the health orders.
    "orders.max_dispatches_per_tick": (4, "up"),
    # city.toml: "rotation defaults to 256 MiB", so the log crossed the
    # doctor's 100 MB check before it ever rotated.
    "events.rotation.max_size_bytes": (256 * 1024 * 1024, "up"),
    # city.toml: "At the 7 d default that is 52,300 closed beads after a week".
    "beads.policies.order_tracking.delete_after_close": ("168h", "up"),
}

# Group names for the Report's "not compared" clause, so one line stays short.
GROUPS = (
    ("formulas.", "formula step timeouts and attempts"),
    ("orders.", "order intervals and timeouts"),
    ("events.rotation.", "the rotation archive age"),
)

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def seconds(value):
    """A duration ("30m", "1h30m", "7d") or a number, in seconds; None if neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if not text:
        return None
    total, number = 0, ""
    for char in text:
        if char.isdigit():
            number += char
            continue
        if char not in UNITS or not number:
            return None
        total += int(number) * UNITS[char]
        number = ""
    return total if not number else None


def _toml(path):
    """The file as a dict; a missing file is an empty table, not an error."""
    try:
        with Path(path).open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        return {}


def _get(table, *keys):
    for key in keys:
        if not isinstance(table, dict) or key not in table:
            return None
        table = table[key]
    return table


def snapshot(city):
    """Every knob of this city a pass could widen, by dotted name.

    Only values the city sets are recorded: an absent knob runs on its default,
    which cannot be a widening. A city without city.toml raises, so a Report
    can say it could not derive the limits instead of printing "none".
    """
    city = Path(city)
    if not (city / "city.toml").is_file():
        raise ValueError(f"no city.toml in {city}")
    config = _toml(city / "city.toml")
    values = {}
    for key, path in (
        ("orders.max_dispatches_per_tick", ("orders", "max_dispatches_per_tick")),
        ("events.rotation.max_size_bytes", ("events", "rotation", "max_size_bytes")),
        ("events.rotation.archive_retain_age", ("events", "rotation", "archive_retain_age")),
        ("beads.policies.order_tracking.delete_after_close",
         ("beads", "policies", "order_tracking", "delete_after_close")),
    ):
        found = _get(config, *path)
        if found is not None:
            values[key] = found
    for path in sorted((city / "orders").glob("*.toml")):
        order = _toml(path).get("order") or {}
        for field in ("interval", "cooldown", "timeout", "check_timeout"):
            if field in order:
                values[f"orders.{path.stem}.{field}"] = order[field]
    for path in sorted((city / "formulas").glob("*.toml")):
        formula = _toml(path)
        for index, template in enumerate(formula.get("template") or []):
            check = (template or {}).get("check") or {}
            if "max_attempts" in check:
                values[f"formulas.{path.stem}.template[{index}].check.max_attempts"] = check["max_attempts"]
            timeout = (check.get("check") or {}).get("timeout")
            if timeout is not None:
                values[f"formulas.{path.stem}.template[{index}].check.timeout"] = timeout
        for index, step in enumerate(formula.get("steps") or []):
            retry = (step or {}).get("retry") or {}
            if "max_attempts" in retry:
                values[f"formulas.{path.stem}.steps[{index}].retry.max_attempts"] = retry["max_attempts"]
    return values


def widened(values):
    """(widenings, uncompared): each widening as (knob, declared, effective)."""
    widenings, uncompared = [], []
    for key in sorted(values):
        spec = DECLARED.get(key)
        if spec is None:
            uncompared.append(key)
            continue
        declared, direction = spec
        effective_seconds, declared_seconds = seconds(values[key]), seconds(declared)
        if effective_seconds is None or declared_seconds is None:
            uncompared.append(key)
            continue
        wider = (effective_seconds > declared_seconds if direction == "up"
                 else effective_seconds < declared_seconds)
        if wider:
            widenings.append((key, declared, values[key]))
    return widenings, uncompared


def describe(keys):
    """The uncompared knobs as short group names, for one Report line."""
    names = []
    for key in keys:
        name = next((label for prefix, label in GROUPS if key.startswith(prefix)), key)
        if name not in names:
            names.append(name)
    return ", ".join(names)
