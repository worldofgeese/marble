#!/usr/bin/env python3
"""Keep the gc pack's formulas on [requires] formula_compiler (bead
home-manager-1fzz), and say so when that copy falls behind the pack.

Every formula of the pinned gascity pack (gascity-packs gascity/formulas)
declares the deprecated `contract = "graph.v2"`, and gc doctor's
formula-requirements check warns once per formula that wins resolution
(internal/doctor/checks_formula_requirements.go): 34 warnings. Upstream has not
changed them (gastownhall/gascity-packs#167, PRs #220 and #678 open; main is
still our pin on 2026-12-01). Gas City resolves a formula name to the
highest-priority layer (pack-spec 2.9: city packs in import order, then the
city's formulas/), so the city imports packs/gc-formula-requires as `gcreq`,
which sorts after `gc`, and that pack holds each such formula byte for byte
except that the contract line is gone and the equivalent block

    [requires]
    formula_compiler = ">=2.0.0"

is appended (formula.UsesGraphCompiler reads either the same way). Not in the
city's formulas/: Marble reads that directory as its own pass formulas
(workflows.py, steps/limits.py, the prompt tests).

A copy can fall behind the pack it shadows: the pre-update pass moves the gc pin
to upstream main (steps/factory-packs.py). So the copy records the pin and the
sha256 of every upstream file it was made from (upstream.json), and this script,
run by `gc doctor` as the city-local check gc-formula-requires, warns (exit 1)
when the gc pin moved, when a copy is not the transform of its recorded
upstream, or when the copy set is not the recorded one. Then regenerate:

    assets/gc-formula-requires.py --write <cached gascity/formulas dir>

It writes a copy only for a file that still declares the contract, so once
upstream drops it the pack empties and the import can go.
"""
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city

CITY = Path(__file__).resolve().parent.parent
PACK = CITY / "packs" / "gc-formula-requires"
MANIFEST = PACK / "upstream.json"
PACK_TOML = CITY / "pack.toml"
CACHE = Path.home() / ".gc" / "cache" / "repos"
CONTRACT = re.compile(r'^contract[ \t]*=[ \t]*"graph\.v2"[ \t]*\r?\n', re.MULTILINE)
REQUIRES = '\n[requires]\nformula_compiler = ">=2.0.0"\n'


def formula_name(filename):
    for ext in (".formula.toml", ".toml"):
        if filename.endswith(ext):
            return filename[:-len(ext)]
    return None


def transform(text):
    """The upstream text with its contract line replaced by the requires block,
    or None when it declares no contract (or already has a [requires] table)."""
    if len(CONTRACT.findall(text)) != 1 or re.search(r"^\[requires\]", text, re.MULTILINE):
        return None
    body = CONTRACT.sub("", text, count=1)
    return body + ("" if body.endswith("\n") else "\n") + REQUIRES


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def gc_pin(pack_toml=None):
    imp = tomllib.loads((pack_toml or PACK_TOML).read_text())["imports"]["gc"]
    return imp["source"], imp["version"]


def write(upstream_dir, pack=PACK, pack_toml=None):
    """Regenerate the copies from upstream_dir; return the names written."""
    source, version = gc_pin(pack_toml)
    formulas = pack / "formulas"
    formulas.mkdir(parents=True, exist_ok=True)
    for old in formulas.glob("*.toml"):
        old.unlink()
    files = {}
    for path in sorted(Path(upstream_dir).iterdir()):
        name = formula_name(path.name)
        if name is None:
            continue
        data = path.read_bytes()
        out = transform(data.decode())
        if out is None:
            continue
        (formulas / f"{name}.toml").write_text(out)
        files[name] = sha256(data)
    (pack / "upstream.json").write_text(json.dumps(
        {"source": source, "version": version, "files": files}, indent=2, sort_keys=True) + "\n")
    return sorted(files)


def cached_formulas(commit, cache=CACHE):
    """The gascity/formulas folder of the cached gascity-packs checkout at
    commit, or None. `gc import upgrade` fetches the pin into the cache."""
    for repo in sorted(Path(cache).glob("*")):
        formulas = repo / "gascity" / "formulas"
        if not formulas.is_dir():
            continue
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True)
        if head.returncode == 0 and head.stdout.strip() == commit:
            return formulas
    return None


def refresh(pack=PACK, pack_toml=None, cache=CACHE):
    """Regenerate the copies from the cached checkout of the gc pin, the step
    factory-packs takes after it moves the pin. Raises when the pin is not a
    sha: pin or its checkout is not in the cache."""
    _, version = gc_pin(pack_toml)
    if not version.startswith("sha:"):
        raise ValueError(f"the gc pack pin {version} is not a sha: pin")
    formulas = cached_formulas(version[4:], cache)
    if formulas is None:
        raise FileNotFoundError(f"no cached gascity-packs checkout at {version[4:12]} in {cache}")
    return write(formulas, pack, pack_toml)


def find_upstream(name, digest, cache=CACHE):
    """The cached upstream file of this name with this sha256, if any."""
    for path in cache.glob(f"*/gascity/formulas/{name}*.toml"):
        if formula_name(path.name) == name and sha256(path.read_bytes()) == digest:
            return path
    return None


def check(pack=PACK, pack_toml=None, cache=CACHE):
    """(problems, notes) for the doctor check."""
    manifest = json.loads((pack / "upstream.json").read_text())
    problems, notes = [], []
    source, version = gc_pin(pack_toml)
    if (source, version) != (manifest["source"], manifest["version"]):
        problems.append(f"gc pack pin is {version} but the copies were made from "
                        f"{manifest['version']}: regenerate with --write")
    have = {p.stem for p in (pack / "formulas").glob("*.toml")}
    want = set(manifest["files"])
    for name in sorted(want - have):
        problems.append(f"{name}: recorded but no copy")
    for name in sorted(have - want):
        problems.append(f"{name}: copy not recorded in upstream.json")
    unverified = 0
    for name in sorted(have & want):
        upstream = find_upstream(name, manifest["files"][name], cache)
        if upstream is None:
            unverified += 1
            continue
        if transform(upstream.read_text()) != (pack / "formulas" / f"{name}.toml").read_text():
            problems.append(f"{name}: copy differs from its upstream {upstream}")
    if unverified:
        notes.append(f"{unverified} copy(ies) not compared: upstream file not in {cache}")
    return problems, notes


def main(argv):
    if argv[:1] == ["--write"] and len(argv) == 2:
        names = write(argv[1])
        print(f"wrote {len(names)} formula copy(ies) to {PACK / 'formulas'}")
        return 0
    if argv == ["--refresh"]:
        try:
            names = refresh()
        except (OSError, ValueError) as exc:
            print(f"gc-formula-requires: cannot refresh the formula copies: {exc}", file=sys.stderr)
            return 1
        print(f"wrote {len(names)} formula copy(ies) to {PACK / 'formulas'} from the gc pin")
        return 0
    if argv:
        print("usage: gc-formula-requires.py [--write UPSTREAM_FORMULAS_DIR | --refresh]", file=sys.stderr)
        return 2
    try:
        problems, notes = check()
    except (OSError, ValueError, KeyError) as exc:
        # exit 1, never 2: a broken guard is a warning, not a failed city.
        print(f"gc-formula-requires: cannot verify the formula copies: {exc}")
        return 1
    manifest = json.loads(MANIFEST.read_text())
    if problems:
        print(f"{len(problems)} gc formula copy problem(s)")
        print("\n".join(problems + notes))
        return 1
    print(f"{len(manifest['files'])} gc formula copies match {manifest['version']}")
    if notes:
        print("\n".join(notes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
