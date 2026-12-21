# A copy of the state repo, for tests

These files are copies. They come from kypris/openclaw-config at commit
f417bc2 (2026-12-21), with the same names and paths:

- `openclaw.quadlets`
- `systemd/user/` (all units and drop-ins)
- `AGENTS.md`
- `docs/runbooks/joshu.md`

Some tests in `marble/city/tests` read state files as input: the deploy
restart map, the unit map, the backup gate and the owner-keep gate. They read
this copy, so the suite passes with `marble/` alone (ADR-0015 step 4). Do not
edit these files to follow the live state. The checks against the real state
are in `marble/city/state_checks`. Refresh the copy only when a test needs a
newer unit, and name the new commit here.
