# Marble retention runbook

Gas City's own retention settings, why the doctor complained, and the order to
apply them in. Written for bead `home-manager-832c.11.3`; measured on the live
city on 2026-11-30 at 06:12–06:30 UTC.

## What the doctor said

| check | state | cause |
|---|---|---|
| `events-log-size` | blocking | `events.jsonl` was 106 MB. The check compares against a hardcoded 100 MB, but `[events.rotation] max_size_bytes` defaults to 256 MiB, so the log crosses the check long before it rotates. |
| `order-tracking-retention` | advisory | 52,300 closed order-tracking beads (28 orders × ~311 closures an hour over the 7 day default). Not a broken watchdog: the sweep keeps the newest 10 closed beads of each order and prunes the rest after the TTL. |
| `order-firing-current` | blocking | `order-tracking-sweep` itself took 56.6 s median per run (p90 72 s, max 149 s) while its order fires every minute, so the sweep was routinely older than its interval. Scanning 52,300 beads is most of that cost. |
| `nudge-unconfirmed` | advisory | gc artifact leak, not a delivery failure — see "Not fixed here". |
| `jsonl-archive` | blocking | local-only mode; the off-box backup is a decision for Tao — see "Not fixed here". |

## What changed

`marble/city/city.toml` gains two tables:

```toml
[events.rotation]
max_size_bytes = 67108864      # 64 MiB, under the doctor's 100 MB check
archive_retain_age = "336h"    # 14 days of archives, ~210 MB

[beads.policies.order_tracking]
delete_after_close = "30m"     # ~300 closed beads (the sweep's floor is 280)
```

The event log measured ~15 MB a day, so 64 MiB is about four days of headroom
and the rotation is invisible in practice. `30m` keeps the sweep's own scan
small — the same fix that clears `order-firing-current` — and moves the history
worth reading into `events.jsonl`, which is now kept for 14 days. The 501-bead
advisory is a function of cadence and TTL, so the floor is 10 closed beads × 28
orders = 280 whatever the window is; `tests/test_city_retention.py` holds both
numbers.

## Order of live commands

Nothing here is safe during a pass window (22:00–23:00 and 05:15–07:00 UTC) or
during Podman auto-update (~00:00–00:15). The city has no running sessions, so
the restart below adopts nothing.

1. Merge the branch, then in the container pull the factory clone and apply:

   ```bash
   podman exec -w /srv/marble/marble marble git pull --ff-only
   podman exec -w /srv/marble/marble marble ./marble/city-apply.sh --check
   #   DRIFT city/city.toml
   podman exec -w /srv/marble/marble marble ./marble/city-apply.sh
   #   applied … ; gc reload → Config reloaded: …
   ```

   `/srv/marble/marble` is Marble's own clone (kypris/marble). Before the
   split of ADR-0015 step 6 it was `/srv/marble/openclaw-config`, the state
   repo's clone, which then held `marble/` too.

   `city-apply.sh` applies the checkout it runs from, so a hand-run here uses
   the clone's HEAD. Deploy instead passes the pass's pushed worktree
   (`MARBLE_SRC`, `MARBLE_SRC_SHA`) and refuses a checkout at another commit.
   It runs `gc reload`, which activates the bead policy at once:
   the next sweep prunes on the 30 m window.

2. Restart the controller so the rotation settings take effect:

   ```bash
   podman exec -w /srv/marble/city marble gc restart
   #   City started under supervisor.   (pid …, drift=unknown, warnings=0)
   ```

   A restart is required, not optional: `gc reload` does not re-read
   `[events.rotation]`. That was measured in a scratch city — after a reload
   the controller kept rotating at the old 1 MiB while the config said 5 MiB,
   and only a restart moved the threshold. `gc events rotate` cannot help on
   Marble: the supervisor binds `0.0.0.0` without `allow_mutations`, so the
   API answers `read_only: mutations disabled: server bound to non-localhost
   address`.

   On start the controller checks the log size once and rotates immediately,
   so the 106 MB file becomes one archive and the active log starts empty:

   ```bash
   podman exec marble sh -c 'ls -l /srv/marble/city/.gc/events.jsonl*'
   #   .gc/events.jsonl                                  <small>
   #   .gc/events.jsonl.archive-20261130T….gz            ~10 MB
   ```

   Rotation is safe with the supervisor running: it writes
   `events.jsonl.archive-<UTC stamp>-seq-<first>-<last>.gz` and starts a fresh
   active file, keeping the sequence numbers continuous.

3. Verify:

   ```bash
   podman exec -w /srv/marble/city marble gc config show | grep -A3 'events.rotation'
   #   [events.rotation]
   #   max_size_bytes = 67108864
   #   archive_retain_age = "336h"

   podman exec -w /srv/marble/city marble gc doctor --json \
     --check events-log-size,order-tracking-retention,order-firing-current
   ```

   `events-log-size` passes at once (the log is now well under 100 MB).
   `order-tracking-retention` clears after one sweep (a minute at most) as the
   52,300 old beads age past 30 m. `order-firing-current` clears once the sweep
   no longer takes a minute — check the first runs with
   `gc order history order-tracking-sweep --limit 5` and confirm the count
   itself:

   ```bash
   podman exec -w /srv/marble/city marble bd list --label order-tracking \
     --json --limit 0 --all --include-infra --include-ephemeral \
     | python3 -c 'import json,sys; b=json.load(sys.stdin); print(len(b), sum(1 for x in b if x.get("closed_at")))'
   ```

   Expect a few hundred, not tens of thousands. The purge is chunky the first
   time (52,000 deletions) and the sweep carries `--confirm`, so the bulk guard
   is satisfied; if the first run is slow enough to be flagged once more, the
   next run is the fast one.

## Not fixed here

- **`nudge-unconfirmed` (214).** Each is a `.gc/sessions/<session>/nudge-
  unconfirmed.log` left by a wisp session that no longer exists: `gc session
  list --state all --json` reports 0 sessions, so 214 of 216 session
  directories are orphans holding only that file. The content says `cause:
  submit delivered but not confirmed (no busy-state indicator for this
  provider family)` — the tmux/opencode transport has no busy-state signal, so
  every nudge is recorded as unconfirmed, and nothing removes the file when the
  session ends. No config, `gc nudge` subcommand or `gc session prune` can
  clear them; this is a gc defect and worth an upstream issue (gc should delete
  the marker when the session closes, and `gc session prune` should reap
  orphaned session directories). Do not `rm` them by hand before that exists.
- **`jsonl-archive`.** Local-only mode needs a remote for
  `/srv/marble/city/.gc/runtime/packs/core/jsonl-archive`, which is an off-box
  backup decision, not a retention setting.
- **`order-firing-current` grace.** Even after this change the 1 m orders
  (`dolt-health`, `beads-health`, `gate-sweep`) can be flagged a second or two
  over their interval; the check has no tolerance for that jitter. That is a gc
  behaviour to raise upstream, not something a city setting can relax.
