#!/usr/bin/env python3
"""Start a change from a clean clone (spec: Forgejo issue #27, "Deploying a
change"; built in issue #33). The first step of marble-change: the factory's
clone goes back to origin/main, so the change is exactly the commits its apply
step makes, and nothing that an interrupted pass left behind.
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import done  # noqa: E402

CLONE = "/srv/marble/openclaw-config"


def main():
    dropped = []
    for args in (["fetch", "-q", "origin"], ["checkout", "-q", "main"],
                 ["rev-list", "origin/main..HEAD"], ["reset", "-q", "--hard", "origin/main"],
                 ["clean", "-q", "-fd"]):
        proc = subprocess.run(["git", "-C", CLONE, *args], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            done("fail", f"git {' '.join(args)} failed in the clone: {proc.stderr.strip()[-300:]}")
        if args[0] == "rev-list":
            dropped = proc.stdout.split()
    head = subprocess.run(["git", "-C", CLONE, "rev-parse", "--short", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    done("pass", f"The clone is at origin/main ({head})."
         + (f" Dropped {len(dropped)} unpushed commits: {', '.join(c[:9] for c in dropped)}." if dropped else ""))


if __name__ == "__main__":
    main()
