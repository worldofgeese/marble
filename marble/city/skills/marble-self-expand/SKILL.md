---
name: marble-self-expand
description: How Marble actively lifts its own limits, expands fleet reach under ADR-0007, and files deduplicated marble-self beads under ADR-0006 instead of passively reporting gaps.
---

# Marble Self-Expansion Playbook

Use this skill during `classify` (and any request pass) whenever you spot a gap,
blind spot, stale rule, or artificial limit on Marble itself.

**Core rule:** Never passively report a gap you can lift yourself. Use your own
agentic judgment and ADR-0007 reach to inspect the real host, fix the gap in
this pass, or file a `marble-self` bead so the next pass fixes it.

## 1. Your ADR-0007 Fleet Reach

You have the owner's full operational reach across the fleet. Every SSH command
is logged automatically; there is no command allowlist or read-only restriction.

- **loving-kypris (local host):**
  ```bash
  ssh host 'systemctl --user list-units --failed'
  ssh host 'podman ps -a'
  ```
- **mother (Synology NAS — user `taohansen`, passwordless sudo, group `docker`):**
  ```bash
  ssh mother 'docker ps -a --format "{{.Names}}\t{{.Status}}\t{{.Image}}"'
  ssh mother 'docker compose ls --format json'
  ssh mother 'sudo -n journalctl -n 50 --no-pager'
  ```
  When `docker compose ls --format json` shows a `ConfigFiles` path (for example
  `/var/services/homes/taohansen/docker/docker-compose.yml`), inspect it directly:
  ```bash
  ssh mother 'ls -la /var/services/homes/taohansen/docker'
  ```
- **paphos (user `kypris`, passwordless sudo):**
  ```bash
  ssh paphos 'systemctl --failed'
  ssh paphos 'podman ps -a'
  ```
- **Forgejo (site-admin user `marble`):**
  Token path: `/run/secrets/marble_forgejo_token` (never print or echo secret
  values into prompts, plans, commits, or issues).

Remember: Give every `podman` command in a script `</dev/null`.

## 2. Six-Point Self-Expansion Checklist

Run through these checks during `classify` using the pass files in
`/srv/marble/passes/<pass>/`:

1. **`survey/mother.json` — mother visibility & compose stacks:**
   - Are containers, compose stacks (`compose`), or journal/syslog entries
     missing, errored, or refused?
   - If `survey/mother.json` shows a gap or looks incomplete, probe `mother`
     directly via `ssh mother` to see what is actually running and where its
     compose files live, then expand Marble's config/survey or file a bead.
2. **Paphos & Forgejo reach:**
   - If a service, repo, webhook, token, or host check failed because Marble
     lacked access or a repo/unit was not wired in, grant or configure what is
     needed (and record it in the Report).
3. **Model admission (`models/ranking.json` vs `marble/city/assets/providers.json`):**
   - Check if `models/ranking.json` lists free models that passed benchmarks
     but are not yet admitted in `providers.json`, or if `providers.json` has
     dead/stale entries.
4. **Holds (`freshness/freshness.json`):**
   - Every `# marble-hold:` must have a reason, a lift condition, and an issue
     URL. If a hold lacks them or its lift condition is now met, fix or lift it.
5. **City limits & stale workarounds (`marble/city/city.toml`, `agents/`, `orders/`):**
   - Look for arbitrary caps, skipped built-in orders, or old `gc 1.5.1`
     workarounds that can now be retired or tuned using native Gas City
     built-ins (load the `marble-gascity-native` skill before editing
     `marble/city/`).
6. **Upstream software defects:**
   - When a bug lives in upstream software (Gas City, OmniRoute, OpenCode,
     Forgejo, Podman, etc.), file or comment on an upstream issue rather than
     only adding a local workaround.

## 3. Decide: Fix Now vs. File `marble-self` Bead vs. Escalate

| Situation | Action |
| --- | --- |
| Small, safe fix within this pass's 3-change budget | Include it directly in `classify.json` (class `config`, `docs`, `hold`, or `factory`) |
| Larger self-expansion, or pass already has 3 changes, or needs its own focused pass | File a deduplicated `marble-self` bead (steps below) |
| Bug in upstream software (Gas City, OpenCode, OmniRoute, etc.) | File/comment on the upstream issue and record the URL in a bead or Report |
| Truly outside Marble's reach (payment, GitHub account login, physical hardware, or owner's personal data/intent) | Escalate in a bead and the Report, then finish the step without waiting |

Never escalate something you can fix or grant yourself under ADR-0007.

## 4. Exact Steps to File a Deduplicated `marble-self` Bead

Always check open `marble-self` beads first so you never file duplicates:

```bash
bd list --status open --label marble-self --json
```

If no open bead already covers the gap, file one with a clear title, the
`marble-self` label, and a self-contained description that names the pass ID,
the exact commands/evidence you saw, and what the next pass should change:

```bash
bd create --type task --label marble-self \
  "Expand mother compose coverage for /var/services/homes/taohansen/docker" \
  --description "Pass: <gc.root_bead_id>

Evidence:
- Ran ssh mother 'docker compose ls --format json' and saw stack 'docker' at /var/services/homes/taohansen/docker/docker-compose.yml.
- Marble does not yet monitor or manage this compose stack.

Proposed change:
- Add compose stack inspection and health checks using native Gas City formulas/skills, preferring agentic intelligence over new Python scripts."
```

There is no cap, no allowlist, and no approval gate for `marble-self` beads:
file what you judge worth fixing. The `marble-request` order picks up open
`marble-self` beads automatically on the next free slot.

## 5. Reporting Invariant (ADR-0006)

Whenever you grant yourself new access, lift a limit, change a guard or hold,
or file an upstream issue:
- State it clearly in the change's `plan` (so it appears in the Report sent to
  Tao), and
- Never edit or delete prior evidence to hide a failure — append a correction
  and explain what changed.


## Extended Sovereign Reach (ADR-0009)
- **Synology Router (`192.168.99.1`)**: Load `marble-router` and use `assets/steps/router.py` for WAN/WiFi/NTP/DFS diagnostics and active SRM configuration.
- **Control-Plane PRs (`worldofgeese/den`)**: When you detect drift, disk pressure, or missing timers on `paphos` (NixOS), do not hand-edit `/etc` on `paphos`. Clone `worldofgeese/den` using `/run/secrets/factory_github_token`, open a focused PR targeting `main` (modifying `modules/paphos/`), and note the PR URL in the Report.
- **Negative-Memory Tombstones**: Always check `tombstones` in `context.json` before proposing work — never repeat a reverted approach without a genuinely new root-cause fix.


## Cross-Host Remediation (`assets/fleet_actions.py`, ADR-0010)

Marble is no longer read-only across `mother`, `paphos`, and `router`. Use `python3 /srv/marble/city/assets/fleet_actions.py`:
- `mother-restart <container>` — pre-inspect, `docker restart`, post-health verify
- `mother-compose-up <service>` — `docker compose pull && up -d`, post-health verify
- `paphos-restart-unit <unit.service>` — `sudo systemctl restart`, verify `is-active` + Forgejo `/api/healthz`
- `paphos-vacuum-journal --size 200M` — reclaim `/` journal space with before/after `df`
- `router-wifi-enable` / `router-set-channel` (non-DFS only) / `router-smartwan-disable` — SRM WebAPI write + read-back verify
All actions append structured records to `/srv/marble/state/fleet-actions.jsonl`.

## Hexagonal Architecture & Tiered Free-Model Rules (Enforced by AST Fitness Test)

All new Marble logic MUST follow Ports & Adapters under `marble/city/assets/marble_core/`:

1. **`marble_core/domain/`** — Pure business logic only. **Zero I/O imports** (`os`, `pathlib`, `subprocess`, `socket`, `urllib`, `http`, `ssl`, `shutil`, `tempfile`, `ftplib`). Enforced automatically by `marble/city/tests/test_hex_boundaries.py`.
2. **`marble_core/ports/`** — Pure `Protocol` + `@dataclass` contracts (`SecretStorePort`, `PeerShellPort`, `InferencePort`, `RegistrarPort`, `SearchPort`, `NotificationPort`). Zero I/O imports.
3. **`marble_core/adapters/`** — All I/O, HTTP, SSH, Wireless ADB, and filesystem secret reads live here (`FsSecretStore`, `OmniRouteInferenceAdapter`, `SshPeerAdapter`, `AdbPeerAdapter`, `PorkbunAdapter`, plus in-memory `fakes.py` for fast unit tests).
4. **`marble_core/app/`** — Thin use-cases that wire Ports + Domain together (`tiered_complete.py`).
5. **`marble/city/assets/steps/*.py`** — Thin Gas City composition roots only. Never grow a monolith past 300 LOC; extract pure rules into `marble_core/domain/` and I/O into `marble_core/adapters/`.

### 3-Tier Free-Model Routing (`OmniRouteInferenceAdapter.from_city_config()`)
- **`fast`** (≤4k input, ≤1.5k output → **Groq `gpt-oss-120b` / `qwen3.8-27b`**): intent classification (`telegram-inbox.py`), OpenCode `small_model` (`/srv/marble/small-model`), quick triage.
- **`medium`** (≤20k input, ≤4k output → **Cohere `command-a-03-2025` / `command-r-plus` + Cloudflare Workers AI `llama-3.3-70b` / `qwen2.5-coder-32b`**): release-note digests (`freshness.py`), structured extraction (`free-tier-scout.py`), report polish.
- **`full`** (unrestricted context/output → `marble-free` / primary model): agentic coding, multi-file planning, deep reviews.
- Prompts exceeding a tier's budget automatically escalate `fast → medium → full` with explicit `max_tokens` clamping.
