"""Where the state repo is (ADR-0015).

The state repo holds the homelab's desired state: openclaw.quadlets,
systemd/user, configs. Marble reads and changes it, but it is not Marble's own
repository. Every step names it through one StateRepoLocation, which
marble_core.adapters.state_repo builds from the settings.
"""
import re
from dataclasses import dataclass

BUNDLE = "openclaw.quadlets"
SYSTEMD_USER = "systemd/user"
# `cd <checkout>` runs unquoted on the host so that ~ expands: a plain path only.
_CHECKOUT = re.compile(r"^~?/[\w./-]+$|^~$")
_SLUG = re.compile(r"^[\w.-]+/[\w.-]+$")


@dataclass(frozen=True)
class StateRepoLocation:
    clone: str          # Marble's clone of the state repo, in the container
    host_checkout: str  # the live checkout on loving-kypris, for host scripts
    issues: str         # the Forgejo owner/name that holds the homelab's issues

    def __post_init__(self):
        if not self.clone.startswith("/"):
            raise ValueError(f"the state repo clone must be an absolute path, not {self.clone!r}")
        if not _CHECKOUT.match(self.host_checkout) or "//" in self.host_checkout:
            raise ValueError(f"the host checkout must be a plain path, not {self.host_checkout!r}")
        if not _SLUG.match(self.issues):
            raise ValueError(f"the issue tracker must be owner/name, not {self.issues!r}")

    @property
    def stack_name(self) -> str:
        """The checkout's directory name, as unit files name it in Volume= and ExecStart=."""
        return self.host_checkout.rstrip("/").rsplit("/", 1)[-1]

    @property
    def bundle(self) -> str:
        return f"{self.clone.rstrip('/')}/{BUNDLE}"
