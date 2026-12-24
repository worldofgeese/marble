# ADR-0010: Cross-Host Autonomous Remediation & Split-Store Reliability

- **Status:** Accepted (2026-12-03)
- **Extends:** ADR-0007 (Owner Trust), ADR-0008 (Native Gas City & Rolling Edge), ADR-0009 (Queen v2)

## Context

An evidence audit on 2026-12-03 identified two structural gaps after deploying Queen v2 (ADR-0009) and Gas City `edge` `[storage]` split (`sqlite-beads` for `gcg-*` infra beads):

1. **Autonomy reliability under split storage:**
   - Agent prompts (`maintainer`, `reviewer`, `scout`) still instructed LLMs to run bare `bd show/update/close` on `gcg-*` infra beads instead of `gc bd`, causing `classify` to burn hundreds of free-tier requests and stall.
   - `stall-watch.py`, `workflows.py`, and `steps/prepare.py` passed `--force` to `gc bd close`, which `sqlite-beads` rejects.
   - `fire-drill.py` returned `ok: true` when `restore-proof.json` was not mounted in the container.
   - Transient Forgejo `502` responses during `mother-recovery-checkpoint` failed `survey`/`context` immediately with no retry.
   - Synology DSM userspace Tailscale delivers inbound SSH to `mother` from `127.0.0.1`, which must be included in `marble@loving-kypris`'s `from=` option in `mother:~/.ssh/authorized_keys`.

2. **Cross-host reach remained read-only outside `loving-kypris`:**
   - `mother`, `paphos`, and `router` were surveyed read-only, with no standardized, verifiable write/remediation surface.

## Decision

1. **Split-store alignment:**
   - All agent prompts use `gc bd show/update/close` for step beads.
   - Drop `--force` from `gc bd close` calls on `gcg-*` infra beads.
   - Retry transient HTTP 502/503/504 and `git fetch` errors with bounded backoff in `_common.py` and `context.py`.
   - Mount `openclaw_db_logical_backups:/srv/marble/state/db-backups:ro` into `marble.container` and make `fire-drill.py` fail when `restore-proof.json` is missing or stale.

2. **Bounded cross-host write engine (`marble/city/assets/fleet_actions.py`):**
   - Provides safe, name-validated, pre/post-verified, JSONL-audited (`/srv/marble/state/fleet-actions.jsonl`) write actions across:
     - `mother`: `mother-restart <container>`, `mother-compose-up <service>`
     - `paphos`: `paphos-restart-unit <unit.service>`, `paphos-vacuum-journal`
     - `router`: `router-wifi-enable`, `router-set-channel` (strictly non-DFS 5GHz / orthogonal 2.4GHz), `router-smartwan-disable`
   - `steps/paphos.py` adds best-effort `ssh paphos` `/` disk and Forgejo backup visibility (closing `home-manager-832c.12.4.2`).
