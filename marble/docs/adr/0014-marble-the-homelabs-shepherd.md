---
status: accepted
---

# Marble as the homelab's shepherd: model-led, woken by faults and an hourly round

Marble ran as a maintenance factory: fixed-schedule passes in a fixed step order, where 11 of 12 pass steps are scripts and only `classify` calls a model (#1096). The scripts decided, and the model mostly did not see the problem. A `classify` session carried about 19.5k tokens of Marble-side prompt, with quotas such as "at most 2 changes" and mandatory writing-style skills. Today nothing emits `homelab.fault`, and only `host-drift` and `mother-recovery-checkpoint` report a unit failure (#1094). 28 of Marble's first 126 commits were reverts, and on 2026-12-16 a pass removed foundryvtt's `CONTAINER_PRESERVE_CONFIG=true` and lost Tao's settings (#1090). ADRs 0005 to 0011 were accepted, but the factory design (#4) and its spec (#27) were never revised to match them (#1089). On 2026-12-19 Tao accepted a new direction: give the agent less to carry and let the model think, with gates instead of scripts that decide (#1091). We adopted a model-led shepherd. The spec "Marble as the homelab's shepherd" (map #1089) records the details.

- A failure wakes a fault agent at once. Marble hears first and has 30 minutes to fix or explain it. `fleet-alert@` stays as a direct Telegram fallback (#1094).
- A shepherd agent makes a model-led round over the whole homelab every hour, in a fresh session, with its memory in beads. It reads a 3–5k-token sensor digest and decides when a pass is needed (#1095, #1097).
- Scripts become sensors that gather facts, or stay gates that a model cannot bypass. Topgrade diagnosis and pass timing move to the model. `homelab-reflex`, `self-watch` and the `reviewer` agent go (#1097).
- Agents claim units with claim beads and a 45-minute lease. A fault never kills a running pass (#1091, #1098).
- Success is measured by five outcome tests in a weekly scorecard, not by jobs that ran (#1090, #1099).

## Considered Options

- **Keep the fixed-schedule factory and tune it**: keeps the script-driven steps that rarely give the problem to a model. It does nothing for faults between passes, so Tao can still notice first.
- **Fault wake-ups only**: fixes the reaction to unit failures but leaves failures on other machines, log patterns and topgrade to the old schedule.
- **Hourly shepherd only**: sees the whole homelab, but a unit failure could wait up to an hour, which breaks the 30-minute target.
- **Fault wake-ups, an hourly shepherd and scripts as sensors (chosen)**: all three together (#1091). Faults get an agent at once, the shepherd covers what has no real-time signal, and scripts feed both without deciding. The minimal-harness evidence (Zechner, 2025-11-30) supports a short prompt doing "just as well", not better, and it used a frontier model (#1091, #1096).

## Consequences

- This supersedes the fixed-schedule parts of the factory design in #4 and #27: the scheduled `maintenance-pass`, the `pre-update-pass` and `post-update-pass` (the nightly update now starts an early shepherd round), and `classify`'s quotas (#1097).
- The gates stay in code: owner-keep, backup-first, rehearsal, claims, tombstones, secret scan, guard files, and settle/undo with automatic revert. `MAX_CHANGES = 3` stays as the one coded limit (#1096, #1097).
- The owner protections from ADR-0006 still apply: Marble never edits its own evidence (invariant 1), the Report names any guard or limit change (invariant 2), and `main` keeps Forgejo branch protection. The hosts, users and secret paths from ADR-0007 stay in the prompt as facts the model cannot find. Reach is now every tailnet machine except Tao's work Mac (#1092, #1096).
- `self-watch`'s direct push to `main` past the gates (`marble-self-watch.toml:31`) ends, because self-watch merges into the shepherd (#1097).
- Marble fixes first and tells after for anything it can undo, and runs migrations alone through `marble-migration.toml` behind the backup-first and rehearsal gates. It asks first only before deleting data, spending money, or messaging anyone except Tao. It files upstream issues as `worldofgeese` without asking (#1092 and its amendments, #1102).
- The shepherd runs on a paid model in its own harness, which needs an amendment to ADR-0003 (#1095).
- Model demand rises to about 900–2,200 calls a day, near the 1,540 peak. Only Zen and NVIDIA can carry it until the prompts shrink (#1100).
- Chaos drills pause until failure wake-ups work. The A/B tests fold into the scout. The Sunday zine becomes the weekly scorecard (#1093).
- How Decapod governs the new design is decided in ADR-0015 (#1101): Marble's software moves to its own repository under Decapod.
