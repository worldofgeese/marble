#!/usr/bin/env python3
"""Refresh the read-only NAS recovery census and retain its public counts."""
import json
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ORDER_TIMEOUT = 960

ROOT = '$HOME/docker/tdarr/recovery-inventory-a7fce73'
CENSUS = '$HOME/.local/share/tdarr-handoffs/20261221-auto-0aacdc4/tdarr/acquisition/run_recovery_inventory.py'
REMOTE = (f'timeout --kill-after=5 21600 python3 -B "{CENSUS}" '
          f'--inventory-root "$(realpath "{ROOT}")" --include-exclusions --cached-only')
PROBE_SCRIPT = '$HOME/tdarr-p2-reconcile-wvng9zg7/probe-isolation-10ec0f3/tdarr/acquisition/probe_recovery_inventory.py'
PROBE = (f'timeout --kill-after=5 140 python3 -B "{PROBE_SCRIPT}" '
         '--inventory-root /volume1/homes/taohansen/docker/tdarr/recovery-inventory-a7fce73')
INTAKE = f'timeout --kill-after=5 140 python3 -B "{ROOT}/intake_observer.py"'
STATE = Path(os.environ.get("MARBLE_TDARR_INVENTORY_STATE") or
             "/srv/marble/state/tdarr-recovery-inventory.json")
STATUSES = {"identity-review", "prior-review", "probe-required", "unmonitored",
            "duplicate-review", "observation-required", "missing-review", "blocked",
            "operation-review", "cooldown", "no-release", "downloaded",
            "awaiting-verification", "restored", "proven", "outside-screen-review",
            "preflight-required"}


def validate(value):
    if not isinstance(value, dict) or not set(value) <= STATUSES or any(
            type(n) is not int or n < 0 for n in value.values()) or sum(value.values()) != 2692:
        raise ValueError("invalid historical counts")
    return value


def validate_exclusions(value):
    allowed = {"source-unavailable-or-unsafe", "prior-review", "historical-provider-missing",
               "historical-multiple-bindings", "current-binding-missing", "current-binding-differs",
               "unmonitored", "identity-now-matches"}
    if not isinstance(value, dict) or not set(value) <= allowed or any(
            type(n) is not int or n < 0 for n in value.values()) or sum(value.values()) != 516:
        raise ValueError("invalid exclusion counts")
    return value


def write_state(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tdarr-inventory-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main():
    if sys.argv[1:] == ["--status"]:
        print(STATE.read_text(), end="")
        return
    probing = sys.argv[1:] == ["--probe"]
    intake = sys.argv[1:] == ["--intake"]
    if sys.argv[1:] and not (probing or intake):
        raise ValueError("unexpected arguments")
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "mother", PROBE if probing else INTAKE if intake else REMOTE],
                            capture_output=True, text=True, timeout=160 if probing or intake else 21625)
    if result.returncode:
        raise ValueError("NAS census failed")
    data = json.loads(result.stdout)
    if intake:
        if not isinstance(data, dict) or set(data) != {"new", "total", "statuses"} \
                or type(data["new"]) is not int or type(data["total"]) is not int \
                or not isinstance(data["statuses"], dict) or any(
                    type(v) is not int or v < 0 for v in data["statuses"].values()) \
                or sum(data["statuses"].values()) != data["total"]:
            raise ValueError("invalid intake counts")
        import time
        write_state(STATE.with_suffix(".intake.json"), dict(data, observed_at=int(time.time())))
        print(json.dumps(data, sort_keys=True))
        return
    if probing:
        if not isinstance(data, dict) or set(data) != {"run", "coverage", "observed_at"}:
            raise ValueError("invalid probe counts")
        for field, keys, maximum in (("run", {"measured", "review", "failed", "changed"}, 25),
                                     ("coverage", {"below", "above", "review", "failed"}, 2692)):
            counts = data[field]
            if not isinstance(counts, dict) or set(counts) != keys or any(
                    type(n) is not int or n < 0 for n in counts.values()) or sum(counts.values()) > maximum:
                raise ValueError("invalid probe counts")
        if type(data["observed_at"]) is not int:
            raise ValueError("invalid observation time")
        write_state(STATE.with_suffix(".probes.json"), data)
        print(json.dumps(data, sort_keys=True))
        return
    if not isinstance(data, dict) or set(data) != {"summary", "exclusions"}:
        raise ValueError("invalid census response")
    counts = validate(data["summary"])
    exclusions = validate_exclusions(data["exclusions"])
    import time
    data = {"observed_at": int(time.time()), "summary": counts, "exclusions": exclusions}
    write_state(STATE, data)
    print(json.dumps(data, sort_keys=True))


def dispatch():
    """Keep the long NAS scan outside the scheduler's order deadline."""
    with STATE.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "census-active"
        subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                          "--worker", str(lock.fileno())],
                         pass_fds=(lock.fileno(),), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return "census-started"


def worker(fd):
    if not os.path.samestat(os.fstat(fd), STATE.with_suffix(".lock").stat()):
        raise ValueError("invalid census lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    state = STATE.with_suffix(".worker.json")
    import time
    write_state(state, dict(status="running", at=int(time.time())))
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        write_state(state, dict(status="failed", at=int(time.time()), error_type=type(error).__name__))
        raise
    write_state(state, dict(status="completed", at=int(time.time())))


if __name__ == "__main__":
    from workflows import deadline
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--worker":
            fd = int(sys.argv[2])
            sys.argv = sys.argv[:1]
            worker(fd)
        elif not sys.argv[1:]:
            deadline(ORDER_TIMEOUT)
            print(dispatch())
        else:
            deadline(ORDER_TIMEOUT)
            main()
    except (OSError, ValueError, subprocess.SubprocessError):
        print("tdarr recovery inventory unavailable; previous observation retained", file=sys.stderr)
        sys.exit(1)
