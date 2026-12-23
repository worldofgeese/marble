"""The marble-free definitions (assets/omniroute-free.json) and the allowlist rows.

omniroute-free.py derives the gateway's combo and connections from these, and
model_catalog.py reads them to know which providers to ask for their models;
both import this module instead of one loading the other by path
(architecture review candidate 12). A definitions file or allowlist this
module refuses is Drift: the definitions and the model allowlist disagree.

The allowlist is assets/providers.json, read by model_providers.py (bead
home-manager-832c.10.16); a connection names the Podman secret that holds its
key, never the value.
"""
import json
from pathlib import Path

import model_providers  # assets/, beside marble_core on sys.path

DEFS_FILE = Path(__file__).resolve().parents[2] / "omniroute-free.json"
CONNECTION_KEYS = {"provider", "name", "url", "secret", "account_secret"}
# The definitions key that names a second secret (Cloudflare's account id).
ACCOUNT_KEY = "account_secret"


class Drift(Exception):
    """The definitions and the model allowlist disagree."""


def read_providers(path=None):
    """Return the allowlist rows as (id, models or None) tuples.

    The rows are data, assets/providers.json, read by model_providers.py (bead
    home-manager-832c.10.16); a missing or malformed table is Drift.
    """
    try:
        rows = model_providers.rows(path or model_providers.FILE)
    except model_providers.Bad as e:
        raise Drift(str(e)) from e
    return [(provider, models) for provider, _label, _shared, models in rows]


def read_defs(path=DEFS_FILE):
    """Load and shape-check the definitions file."""
    defs = json.loads(Path(path).read_text())
    if not isinstance(defs, dict):
        raise Drift(f"{path} is not an object")
    for field in ("gateway", "inference", "combo", "connections"):
        if field not in defs:
            raise Drift(f"{path} has no {field}")
    combo = defs["combo"]
    if not isinstance(combo, dict) or not isinstance(combo.get("name"), str):
        raise Drift(f"{path} has no combo name")
    if not isinstance(defs["connections"], list):
        raise Drift(f"{path} connections is not a list")
    for conn in defs["connections"]:
        if not isinstance(conn, dict) or not {"provider", "url"} <= set(conn):
            raise Drift(f"connection is not an object with provider and url: {conn!r}")
        extra = set(conn) - CONNECTION_KEYS
        if extra:
            raise Drift(f"connection {conn['provider']} carries unsupported keys: "
                        f"{sorted(extra)}")
        for key in ("secret", ACCOUNT_KEY):
            if key in conn and not isinstance(conn[key], str):
                raise Drift(f"connection {conn['provider']} has a non-string {key} name")
        if ACCOUNT_KEY in conn and conn.get(ACCOUNT_KEY) == conn.get("secret"):
            raise Drift(f"connection {conn['provider']} reads one secret twice")
    direct_only = defs.get("direct_only") or {}
    if not isinstance(direct_only, dict):
        raise Drift(f"{path} direct_only is not an object")
    deferred = defs.get("deferred") or {}
    if not isinstance(deferred, dict):
        raise Drift(f"{path} deferred is not an object")
    connected = {conn["provider"] for conn in defs["connections"]}
    for provider, reason in deferred.items():
        if not isinstance(provider, str) or not provider:
            raise Drift(f"{path} deferred entry has no provider id: {provider!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise Drift(f"{path} deferred entry {provider} has no reason")
        if provider in connected:
            raise Drift(f"{path} defers {provider} and connects it")
    combo_only = defs.get("combo_only") or {}
    if not isinstance(combo_only, dict):
        raise Drift(f"{path} combo_only is not an object")
    for provider, reason in combo_only.items():
        if not isinstance(provider, str) or not provider:
            raise Drift(f"{path} combo_only entry has no provider id: {provider!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise Drift(f"{path} combo_only entry {provider} has no reason")
        if provider not in connected:
            raise Drift(f"{path} calls {provider} combo_only but does not connect it")
        if provider == defs.get("gateway_provider"):
            raise Drift(f"{path} calls the gateway provider {provider} combo_only")
        if provider in direct_only:
            raise Drift(f"{path} calls {provider} combo_only and direct_only")
        if provider in deferred:
            raise Drift(f"{path} calls {provider} combo_only and deferred")
    return defs
