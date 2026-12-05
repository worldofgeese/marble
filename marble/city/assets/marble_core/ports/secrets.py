"""SecretStorePort — read-only secret retrieval contract."""
from typing import Protocol


class SecretStorePort(Protocol):
    def get(self, name: str, *, env_var: str = "") -> str:
        """Return the trimmed secret value, or '' if unavailable."""
        ...
