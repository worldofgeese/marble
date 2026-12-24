# ADR-0008: Queen of the Homelab — Nativemaxx Gas City Vision & Multi-Rig Architecture

## Status

Accepted, in force, 2026-12-02. Decided by the owner (quoted below) and
tracked under fleet epic `home-manager-832c.15` (`.15.1`–`.15.8`) alongside
`home-manager-832c.9.1` (`gc` edge upgrade). Builds directly on
[ADR-0006](0006-marble-files-requests-against-itself.md) (self-directed
requests) and [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (owner-level
trust and reach).

## Context

The owner, 2026-12-02:
- *"We want as much of the behavior of gas city to use as much native built-ins of gascity as possible relying on agentic intelligence uber alles."*
- *"Do it all nativemaxx it. In addition keep in mind that because Marble runs on free tier models and you are a super genius it's important to be very explicit and detailed in all the native gas city finery so the agents have help for their poor little brains."*
- *"Makes sure you monitor and validate all behavior end to end so you don't just shoot stuff into the sun. Any changes you make should get full monitor and remedial loops of improvement by you so you can observe the effects of what you create like a scientist."*
- *"Queen of my entire homelab."*

Marble started as a scheduled maintenance factory for a single repository
(`kypris/openclaw-config` on `loving-kypris`) built around custom Python glue
written to work around earlier Gas City (`gc 1.5.1`) limits and narrow
read-only host boundaries (ADR-0005). With ADR-0007 granting full owner-level
reach across `loving-kypris`, `mother`, `paphos`, and Forgejo (site admin),
and with Gas City natively supporting city-pack skills, multi-rig management,
event-driven orders, native model upstreams, and session introspection, the old
single-repo / Python-heavy shape is no longer the ceiling.

## Vision

Marble is the **autonomous Queen of the entire homelab** — an agentic,
self-expanding, self-healing operations intelligence that governs every host,
stack, and repository in the fleet (`loving-kypris`, `mother`, `paphos`,
Forgejo, and future machines) using **native Gas City primitives** and
**free-tier models**, backed by auditable Git history, verified backups, and
scientist-grade live verification.

## Architectural Decisions

### 1. Nativemaxx Gas City Built-Ins Über Alles
Prefer native Gas City mechanisms over bespoke Python scripts and wrappers:
- **Native city-pack skills** (`marble/city/skills/<name>/SKILL.md`, materialized
  by `gc` into `.opencode/skills/`): teach agents how to use `gc` and how to
  self-expand (`marble-gascity-native`, `marble-self-expand`, landed in
  `754836d`).
- **Native `[[rigs]]`** in `city.toml`: each managed host/stack repo is a
  first-class Gas City rig rather than an ad-hoc SSH side-effect.
- **Native `gc event emit` + `trigger = "event"` orders**: fast event-driven
  reflexes instead of waiting up to 12 hours for the next scheduled pass.
- **Native `[upstreams.*]`, `option_defaults`, and `opt_model`** (unlocked by
  `home-manager-832c.9.1`, `gc` edge upgrade): replace custom model-selection
  and fallback Python scripts with native Gas City routing.
- **Retire `gc 1.5.1` workarounds** once on `gc` edge (`home-manager-832c.15.7`).

### 2. Free-Model-First Cognitive Architecture
Marble runs primarily on **free-tier models** (OpenCode Zen, Omniroute free
providers, Nvidia NIM, etc.). Free models fail when given huge monolithic
prompts, implicit conventions, or unbounded open-ended steps (for example,
`minimax-m3.1-flash` spinning for 4+ hours / 260K tokens after already passing
`classify-check.json`, fixed in `13cff98` / `home-manager-832c.11.39`).

Therefore:
- **Be explicit and detailed in native Gas City skills and prompts**: give
  exact commands, exit criteria, anti-patterns, and explicit completion steps
  so free-tier models never have to guess.
- **Split the monolithic `maintainer` role into lean, single-purpose roles**
  (`scout`, `classifier`, `builder`, `reviewer`, `reporter` —
  `home-manager-832c.15.2`) so each step fits comfortably in a small context
  window.
- **Cross-model adversarial review**: never let the same free model both author
  a risky change and approve it; pair a builder model with an independent
  reviewer model on a different provider/family.
- **Hard stall/wall-clock safety nets**: `stall-watch.py` enforces a 60-minute
  wall-clock cap (`MAX_STEP_MINUTES = 60`), preserves already-verified
  `classify.json` when a model forgets to close its bead, and closes with
  `bd close --force` (`13cff98`).

### 3. Multi-Rig Dominion (`home-manager-832c.15.1`)
Expand Marble beyond `openclaw-config` by bringing every homelab stack under
Git + native Gas City `[[rigs]]`:
- **`openclaw-config`** (`loving-kypris`, primary rig)
- **`mother-stack`** (`kypris/mother-stack` on Forgejo, bootstrapped from
  `mother:/var/services/homes/taohansen/docker/docker-compose.yml` with strict
  `.gitignore` excluding `.env*`, `*.bak*`, and runtime data dirs — zero
  secrets in Git)
- **Future rigs**: `paphos` services and `den` / `home-manager` slices as
  Marble extends her dominion under ADR-0007.

### 4. Real-Task Free-Model Self-Benchmarking (`home-manager-832c.15.3`)
Synthetic "hello world" smoke tests do not predict whether a free model can
produce valid `classify.json`, close beads cleanly, or edit Compose/Quadlet
files without hallucinating. Track real pass outcomes (schema validity,
completion rate, token burn, wall-clock duration, stall rate) per model and
feed rankings directly into native `[upstreams.*]` fallback chains.

### 5. Event-Driven Homelab Reflexes (`home-manager-832c.15.4`)
A 12-hour maintenance pass is too slow for acute homelab faults. Emit native
`gc event emit` events from lightweight probes / webhooks (container crashloop,
OOM kill, disk > 85%, TLS cert expiry, backup failure, host unreachable) and
trigger fast `trigger = "event"` Gas City orders that diagnose and heal in
seconds-to-minutes.

### 6. Living Cross-Host Topology Map (`home-manager-832c.15.5`)
Maintain a machine-generated, always-fresh cross-host map (`fleet-map.json`
and human-readable `FLEET.md`) covering every host (`loving-kypris`, `mother`,
`paphos`), Tailscale/LAN addresses, containers/units, Compose stacks, reverse
proxies, volumes, backups, and Forgejo repos — updated on every survey so
both Marble's free-tier agents and future human/AI agents share one ground
truth.

### 7. Cross-Host Resilience & Autonomous Optimization (`15.6`, `15.8`)
- **Off-box watchdog on `paphos` (`home-manager-832c.15.6`)**: if
  `loving-kypris` or the `marble` container itself wedges or dies, a
  lightweight watchdog on `paphos` detects silence, alerts Tao, and can
  trigger recovery.
- **Autonomous `pi-autoresearch` optimization loops (`home-manager-832c.15.8`)**:
  use `pi-autoresearch` (`npm:pi-autoresearch`, harness at
  `/home/worldofgeese/fleet/marble-autoresearch/.auto/`) to iteratively
  minimize `prompt_tokens` and `skill_tokens` while keeping all 60+ contract
  and behavioral checks green — empirically optimizing Marble's prompts, skills,
  and role boundaries rather than tuning by intuition.
- **Scientist-grade end-to-end live verification**: never declare work done
  from unit tests alone. Every change is deployed live (respecting freeze
  windows: 22:00–23:00, 00:00–00:15, 05:15–07:00 UTC), observed during an
  actual live pass (`gc order run maintenance-pass`, `gc session peek`,
  artifact inspection), and remedied immediately if anomalies appear.

## Roadmap & Tracking (Fleet Beads)

Epic: **`home-manager-832c.15`** (in `worldofgeese/den` beads tracker)

| Bead | Status | Scope |
|------|--------|-------|
| `home-manager-832c.12.26` | Closed (`754836d`) | Native Gas City skills (`marble-self-expand`, `marble-gascity-native`), ADR-0007 reach in prompts/formulas, `mother` Compose discovery |
| `home-manager-832c.11.39` | Closed (`13cff98`) | Fix stuck pass bug: `stall-watch.py` `--force` close, 60m wall-clock cap, preserve verified `classify.json` |
| `home-manager-832c.15.8` | Closed (`1bd5b73`) | Persistent `pi-autoresearch` install + `.auto/` harness (optimized `prompt_tokens` 4285 -> 2789, `skill_tokens` 3059 -> 2411, all checks green) |
| `home-manager-832c.15.1` | Closed (`1bd5b73`) | Multi-Rig Dominion: `kypris/mother-stack` repo + native `[[rigs]]` in `city.toml`, live-bound (`ms`) with Dolt backup coverage |
| `home-manager-832c.15.2` | Closed (`1bd5b73`) | Optimized `maintainer` + lean `reviewer` & `scout` agents live in `marble/city/agents/` |
| `home-manager-832c.9.1` | Closed (`5234ec4`) | Switched Marble to rolling Gas City `edge` (`a83a63d`, image `localhost/marble:edge-a83a63d-20261202`), digest-verified `factory-build.py`, commit-aligned `factory-packs.py`, 0 `gc doctor` errors |
| `home-manager-832c.15.3` | Closed (`f0ad714`) | Real-task free-model self-benchmark (`assets/model-bench.py` + `orders/model-bench.toml` 24h cooldown) feeding `/srv/marble/model-bench.json` into `pick-model.py` |
| `home-manager-832c.15.4` | Closed (`1bd5b73`) | Event-driven homelab reflexes (`orders/homelab-reflex.toml` on `homelab.fault` + `formulas/homelab-reflex.toml`) |
| `home-manager-832c.15.5` | Closed (`1bd5b73`) | Living cross-host topology map (`assets/fleet-map.py` + `orders/fleet-map.toml` 6h cooldown -> `/srv/marble/FLEET.md`, `rigs=3, repos=14`) |
| `home-manager-832c.15.6` | Closed | Off-box Marble LAN/Tailscale watchdog + Forgejo standby check on `paphos` (`modules/paphos/ops.nix` in `worldofgeese/den` + `deadman-ping.py` LAN ping) |
| `home-manager-832c.15.7` | Closed (`f0ad714`) | Retired `gc 1.5.1` `binding-snapshot` skip on `gc edge`, configured `mother-stack` Dolt backup (`proxied-backup-coverage` ok), verified `gc lint` ok, updated `marble-gascity-native` skill with `edge` commands |

## Where Future Agents Should Start

1. **This ADR (`docs/adr/0008-queen-of-the-homelab-nativemaxx-vision.md`)** — overall vision, principles, and roadmap.
2. **[ADR-0006](0006-marble-files-requests-against-itself.md) & [ADR-0007](0007-marble-acts-with-the-owners-trust.md)** — Marble's authority, trust model, and invariants (never edit own evidence; name every guard/access change in the Report; untrusted data stays untrusted).
3. **`marble/city/skills/marble-gascity-native/SKILL.md` & `marble/city/skills/marble-self-expand/SKILL.md`** — the live Gas City native skills every Marble agent loads.
4. **`marble/city/city.toml` & `marble/city/formulas/maintenance-pass.toml`** — the live city topology, rigs, agents, and pass formula.
5. **Fleet beads (`bd show home-manager-832c.15` in `worldofgeese/den`)** — live status, dependencies, and proof notes for every phase.
6. **Autoresearch harness (`/home/worldofgeese/fleet/marble-autoresearch/.auto/`)** — `prompt.md`, `measure.sh`, `checks.sh`, `ideas.md` for prompt/role optimization loops.
