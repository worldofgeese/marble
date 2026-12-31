"""Record a completed upgrade or clean rollback. Failed/partial rollbacks stay host alerts."""
import sys

from marble_core.adapters.gc_mail import GcMailNotifier
from marble_core.domain.attention import routine
from marble_core.ports.notify import Notice


def main(subject: str, body: str, key: str) -> None:
    notice = Notice(subject, body, False, key, "factory-result")
    if not routine(notice.kind):
        raise ValueError("factory result must use the host alert path")
    # Propagate errors: the host owns retries even if the factory is unavailable.
    GcMailNotifier().record(notice)


if __name__ == "__main__":
    main(*sys.argv[1:])
