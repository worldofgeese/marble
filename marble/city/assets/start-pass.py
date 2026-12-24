#!/usr/bin/env python3
"""Start one maintenance pass when the shepherd decides (ticket #1110, spec #1104 §6).

    start-pass.py <pre-update|post-update> --why "<reason>" [--focus "<one change>"]

No schedule starts passes any more; the shepherd calls this, and it runs the
pre-update-pass or post-update-pass order by hand (both are manual orders now,
their check lines kept as the windows order-check.py reads). It refuses:
- while passes are held (`order-check.py hold`, ADR-0015 step 6);
- while a pass or request is open (background workflows such as model-rank
  do not count);
- a pre-update pass outside 22:00-23:00 UTC, or a second one that night;
- a post-update pass during the nightly update (22:00-05:15 UTC);
- a pass past shepherd.START_PASS_MAX in 24 hours, unless it is the day's
  first post-update pass: passes started by hand the day before must not cost
  the morning its pass (the post-update pass of 2026-12-24 was refused so).
A refusal exits 1 and says why; bd or gc not answering exits 75. Every start
is logged in state/start-pass.jsonl, which the digest counts."""
import argparse
import fcntl
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import shepherd  # noqa: E402
from exitcodes import EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402
from workflows import deadline, run, workflows  # noqa: E402

_spec = importlib.util.spec_from_file_location("order_check", Path(__file__).with_name("order-check.py"))
order_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(order_check)

DEADLINE = 120
LOCK = shepherd.STATE_DIR / "start-pass.lock"
NIGHT_ENDS = "05:15"  # the nightly update is done by then (the old post-update window opened here)
PASSES = {"maintenance-pass", "pre-update-pass", "post-update-pass"}


def kind_of(bead, name):
    return (bead.get("metadata") or {}).get("gc.var.kind") or name.removesuffix("-pass")


def refusal(kind, now, open_now, recent):
    """Why a pass of this kind may not start now, or None."""
    reason = order_check.held(now)
    if reason:
        return f"passes are held ({reason}); order-check.py release ends the hold"
    busy = order_check.foreground(open_now)
    if busy:
        return f"{', '.join(busy)} is open; wait for it"
    day = [(b, n) for b, n in recent if n in PASSES and order_check.created(b) > now - timedelta(hours=24)]
    opens = now.replace(hour=shepherd.PRE_UPDATE[0], minute=0, second=0, microsecond=0)
    closes = opens.replace(hour=shepherd.PRE_UPDATE[1])
    morning = order_check.slot(now, NIGHT_ENDS)
    first_post = kind == "post-update" and not any(
        kind_of(b, n) == "post-update" and order_check.created(b) >= morning for b, n in day)
    if len(day) >= shepherd.START_PASS_MAX and not first_post:
        return f"{len(day)} passes started in the last 24 hours (limit {shepherd.START_PASS_MAX})"
    if kind == "pre-update":
        if not opens <= now < closes:
            return "a pre-update pass starts only from 22:00 to 23:00 UTC"
        if any(kind_of(b, n) == "pre-update" and order_check.created(b) >= opens for b, n in day):
            return "tonight's pre-update pass already started"
    elif now >= opens or now < morning:
        return f"no post-update pass during the nightly update (22:00-{NIGHT_ENDS} UTC)"
    return None


def root_of(out):
    try:
        data = json.loads(out)
    except ValueError:
        return out.strip()[:80]
    if isinstance(data, dict):
        for key in ("root_id", "id", "wisp_id", "bead_id"):
            if data.get(key):
                return str(data[key])
    return out.strip()[:80]


def main(argv, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("kind", choices=["pre-update", "post-update"])
    parser.add_argument("--why", required=True)
    parser.add_argument("--focus", default="")
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("refused: another start-pass is running")
            return EX_REFUSED
        try:
            why = refusal(args.kind, now, list(workflows()),
                          list(workflows(include_closed=True, created_after=now - timedelta(hours=24))))
            if why:
                print(f"refused: {why}")
                return EX_REFUSED
            cmd = ["gc", "order", "run", f"{args.kind}-pass", "--json"]  # the order fixes the kind
            if args.focus:
                cmd += ["--var", f"focus={args.focus}"]
            root = root_of(run(*cmd))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            print(f"start-pass: no answer ({type(e).__name__}: {str(e)[:200]})", file=sys.stderr)
            return EX_TEMPFAIL
        # The pass has started; a ledger that cannot be written must not read as
        # "no answer", or the caller would start a second pass.
        try:
            with open(shepherd.START_PASS_LEDGER, "a") as ledger:
                ledger.write(json.dumps({"at": shepherd.stamp(now), "kind": args.kind, "focus": args.focus,
                                         "why": args.why[:300], "root": root}) + "\n")
        except OSError as e:
            print(f"start-pass: {root} started, but the ledger was not written: {e}", file=sys.stderr)
    print(f"started {root} ({args.kind} pass)")
    return EX_OK


if __name__ == "__main__":
    deadline(DEADLINE)
    sys.exit(main(sys.argv[1:]))
