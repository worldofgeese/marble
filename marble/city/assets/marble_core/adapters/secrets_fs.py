"""Filesystem + environment secret store adapter."""
import os
from pathlib import Path


class FsSecretStore:
    def __init__(self, secrets_dir: str = "/run/secrets"):
        self._dir = Path(secrets_dir)

    def get(self, name: str, *, env_var: str = "") -> str:
        if env_var:
            val = os.environ.get(env_var, "").strip()
            if val:
                return val
        path = self._dir / name
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""
