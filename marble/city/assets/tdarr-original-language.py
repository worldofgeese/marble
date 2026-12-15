#!/usr/bin/env python3
"""Refresh Tdarr's original-language lookup on mother (bead
home-manager-zv28.17), and mail `human` once per failure episode.

The tdarr-original-language order runs this hourly, with no model. It runs
tdarr/original-language/build-lookup.py from kypris/mother-stack on mother over
`ssh mother` (marble/ssh_config). That script reads Radarr's and Sonarr's
originalLanguage and writes /volume1/video/.tdarr/original-language.json, which
the Tdarr plugin reads to pick the default audio track. It writes nothing else
and keeps the old file when it fails.

A failure (ssh does not answer, the script is missing, exits non-zero or runs
out of time) opens an episode after CONFIRM failed runs in a row. The episode
mails once (`gc mail send human ... --dedup tdarr-lookup-<start>`) and ends
with a silent all-clear after CONFIRM good runs in a row. A good run is
otherwise silent.

`--dry-run` runs the script with --dry-run (it writes nothing), prints the mail
it would send and saves no state.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parent / "steps"))
from workflows import budget, deadline, run, time_left  # noqa: E402
from _common import clip, host_command, sentences  # noqa: E402

DOCKER_DIR = "/volume1/homes/taohansen/docker"  # kypris/mother-stack on mother
SCRIPT = "tdarr/original-language/build-lookup.py"
LOOKUP = "/volume1/video/.tdarr/original-language.json"
TITLE_SCRIPT = "tdarr/policy/title_policy.py"
TITLE_OVERRIDES = "tdarr/policy/title-overrides.json"
TITLE_LOOKUP = "/volume1/video/.tdarr/title-policy.json"
ORDER_TIMEOUT = 120  # orders/tdarr-original-language.toml timeout
SSH_CAP = 90
MAIL_TIMEOUT = 20
MAIL_RESERVE = 20  # time the mails keep
REMOTE_MARGIN = 5  # the remote timeout ends this long before the local one
MISSING = 3  # exit code of the remote script when build-lookup.py is absent
CONFIRM = 2  # failed runs in a row that open an episode, good runs that end it
EPISODE = "lookup"
STATE = Path(os.environ.get("MARBLE_TDARR_LANG_STATE")
             or "/srv/marble/state/tdarr-original-language.json")


def remote_script(dry_run):
    option = " --dry-run" if dry_run else ""
    return (f"cd {DOCKER_DIR} || exit 1; "
            f"[ -f {SCRIPT} ] || {{ echo '{DOCKER_DIR}/{SCRIPT} is not on mother' >&2; "
            f"exit {MISSING}; }}; "
            f"[ -f {TITLE_SCRIPT} ] && [ -f {TITLE_OVERRIDES} ] || {{ "
            f"echo 'title policy source is not on mother' >&2; exit {MISSING}; }}; "
            f"python3 -B {SCRIPT}{option} && exec python3 -B {TITLE_SCRIPT} "
            f"--overrides {TITLE_OVERRIDES} --output {TITLE_LOOKUP}{option}")


def refresh(dry_run):
    """None when the lookup was refreshed, else why not (one line)."""
    left = time_left()
    limit = SSH_CAP if left is None else min(SSH_CAP, left - MAIL_RESERVE)
    if limit < 10:
        return f"only {max(limit, 0):.0f} s left to run it"
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mother",
                              host_command(remote_script(dry_run), limit - REMOTE_MARGIN)],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=budget(limit))
    except subprocess.TimeoutExpired as e:
        return f"ssh mother gave no answer within {e.timeout:.0f} s"
    except OSError as e:
        return f"cannot run ssh: {clip(str(e), 200)}"
    err = (out.stderr.strip().splitlines() or [""])[-1]
    if out.returncode == 0:
        return None
    if out.returncode == 124:
        return "build-lookup.py ran out of time on mother (exit 124)"
    if out.returncode == 255:
        return f"ssh mother failed: {clip(err or 'exit 255', 200)}"
    if out.returncode == MISSING:
        return clip(err or f"{SCRIPT} is not on mother", 200)
    return f"build-lookup.py exited {out.returncode}" + (f": {clip(err, 200)}" if err else "")


def load_state():
    try:
        data = json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"tdarr-original-language: the state {STATE} is unreadable ({clip(str(e), 80)}); "
              "starting over", file=sys.stderr)
        return {}
    episode = data.get("episode") if isinstance(data, dict) else None
    if not (isinstance(episode, dict) and isinstance(episode.get("since"), str)):
        return {}
    try:
        datetime.fromisoformat(episode["since"])
    except ValueError:
        return {}
    for count in ("bad", "good"):
        if not isinstance(episode.get(count), int) or isinstance(episode.get(count), bool):
            episode[count] = 0
    episode["alerted"] = episode.get("alerted") is True
    return {"episode": episode}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(STATE.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE)


def key(since):
    return f"tdarr-{EPISODE}-{int(datetime.fromisoformat(since).timestamp())}"


def mail(subject, text, dedup, dry_run):
    """Send one mail to human. True when sent (or printed), False when --dedup
    found a live copy."""
    if dry_run:
        print(f"would mail: {subject}\n  key: {dedup}\n  {text}")
        return True
    out = run("gc", "mail", "send", "human", "-s", subject, "-m", text,
              "--dedup", dedup, "--json", timeout=MAIL_TIMEOUT)
    line = (out.strip().splitlines() or ["{}"])[-1]
    return not json.loads(line).get("already_done")


def why(e):
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no answer within {e.timeout:.0f} s"
    if isinstance(e, subprocess.CalledProcessError):
        return ((e.stderr or "").strip().splitlines() or [f"exit {e.returncode}"])[-1][:200]
    return clip(str(e), 200)


def main(argv=None, now=None):
    dry_run = "--dry-run" in (argv if argv is not None else sys.argv[1:])
    now = now or datetime.now(timezone.utc)
    state = load_state()
    problem = refresh(dry_run)
    episode = state.get("episode")
    failed = 0
    if problem:
        print(f"tdarr-original-language: {problem}", file=sys.stderr)
        if episode is None:
            episode = state["episode"] = {"since": now.isoformat(), "alerted": False,
                                          "bad": 0, "good": 0}
        episode["bad"], episode["good"] = episode["bad"] + 1, 0
        if not episode["alerted"] and episode["bad"] >= CONFIRM:
            text = sentences([
                f"Marble cannot refresh Tdarr's original-language lookup ({LOOKUP} on mother)",
                f"It failed {episode['bad']} runs in a row",
                f"Error: {problem}",
                "The old lookup stays in place, so Tdarr keeps using it, but titles added "
                "since then get the source's default audio track",
                f"See {DOCKER_DIR}/tdarr/original-language/RUNBOOK.md"])
            try:
                sent = mail("Marble: Tdarr — original-language lookup is not refreshing",
                            text, key(episode["since"]), dry_run)
                episode["alerted"] = True
                print("tdarr-original-language: " + ("mailed Tao" if sent else
                                                    "already mailed Tao"))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
                print(f"tdarr-original-language: cannot mail: {why(e)}", file=sys.stderr)
                failed += 1
    elif episode is not None:
        if not episode["alerted"]:
            del state["episode"]  # failed once and recovered: never an episode
        else:
            episode["good"], episode["bad"] = episode["good"] + 1, 0
            if episode["good"] >= CONFIRM:
                try:
                    mail("[silent] Marble: Tdarr — original-language lookup is fine again",
                         sentences(["The original-language lookup on mother refreshes again",
                                    f"The problem started {episode['since']}"]),
                         key(episode["since"]) + "-clear", dry_run)
                    del state["episode"]
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                        ValueError) as e:
                    print(f"tdarr-original-language: cannot mail the all-clear: {why(e)}",
                          file=sys.stderr)
                    failed += 1
    if not dry_run:
        try:
            save_state(state)
        except OSError as e:
            print(f"tdarr-original-language: cannot save the state: {e}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
