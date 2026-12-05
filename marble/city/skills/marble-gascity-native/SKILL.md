---
name: marble-gascity-native
description: Reference for using native Gas City built-ins (formulas v2, orders, agents, upstreams, packs, skills, worktrees, beads, mail) and agentic intelligence instead of custom Python scripts.
---

# Gas City Native Built-ins Reference

Load this skill whenever you plan or implement changes inside `marble/city/`.

**Architectural mandate:** Use native Gas City built-ins as much as possible,
relying on **agentic intelligence über alles**. Do NOT add custom Python
scripts in `assets/` when a native Gas City primitive + an agent step + a clear
skill/prompt can do the job.

## 1. The Six Gas City Primitives

Gas City hardcodes zero roles. Everything composes from six primitives:

1. **Agent** (`agents/<name>/agent.toml` + `prompt.template.md`): WHO does the
   work. Defined by five orthogonal axes:
   - `provider`: harness CLI (`opencode`, `claude`, `codex`, `gemini`, ...)
   - `option_defaults`: `{ model = "...", effort = "low|medium|high|xhigh|max" }`
   - `upstream`: named `[upstreams.<name>]` entry (`base_url`, `api_key = "$VAR"`)
   - `session`: transport (`acp` or tmux)
   - `[session] provider`: city runtime backend
2. **Bead** (`bd` / `gc bd`): WHAT the work is. Durable state that survives
   crashes (`open` -> `in_progress` -> `closed`). Tasks, mail, sessions, and
   convoys are all beads.
3. **Formula** (`formulas/<name>.toml`): HOW a multi-step job runs. Compiles
   into a bead graph driven by the orchestrator outside any single session.
4. **Rig** (`[[rigs]]` in `city.toml`): WHERE work happens (a git repo with its
   own bead namespace and agent scope).
5. **Pack** (`pack.toml` + `skills/` + `formulas/` + `orders/` + `agents/`):
   CONFIGURES the city. The city itself is the root pack.
6. **Event** (`gc events`): OBSERVE activity (`bead.created`, `bead.closed`,
   `session.woke`, `order.fired`, `controller.started`).

## 2. Formulas v2 Quick Reference

Always opt into v2 for new or refactored formulas:

```toml
formula = "my-workflow"
description = "What this workflow does"

[requires]
formula_compiler = ">=2.0.0"
```

Key v2 step constructs (use these instead of writing Python control loops!):

- **Routing:** `metadata = { "gc.run_target" = "maintainer" }` routes a step to
  an agent or pool.
- **Per-step model/effort override:** `opt_model` and `opt_effort` in step
  `metadata` (validated against the provider's options schema).
- **External prompt files:** `description_file = "../assets/..."` keeps long
  step instructions out of TOML and lets higher-priority pack layers override
  prose cleanly.
- **Self-checking loop (`[steps.check]`):** Orchestrator re-runs the agent step
  until the exec check exits 0 or `max_attempts` is exhausted:
  ```toml
  [steps.check]
  max_attempts = 3

  [steps.check.check]
  mode = "exec"
  path = "assets/checks/my-check.py"
  timeout = "60s"
  ```
- **Transient retry (`[steps.retry]`):**
  ```toml
  [steps.retry]
  max_attempts = 3
  on_exhausted = "hard_fail"   # or "soft_fail"
  ```
- **Runtime fan-out (`[steps.on_complete]`):** Expands an expansion formula over
  a step's output list (`for_each = "output.items"`, `bond = "<expansion>"`,
  `sequential = true` or `parallel = true`).
- **Inheritance:** `extends = ["parent-formula"]` inherits steps and vars;
  redefining a step ID replaces that step cleanly.
- **Scopes & teardown:** `gc.scope_name`, `gc.scope_role = "teardown"`,
  `gc.on_fail = "abort_scope"` for cleanup that runs after a scope settles.
- **Never use:** `contract = "graph.v2"` (deprecated), `[steps.tally]` (removed),
  or `phase = "vapor"` for new v2 workflows.

## 3. Native Orders Quick Reference (`orders/<name>.toml`)

Prefer `formula = "..."` (dispatched to an agent/pool) over `exec = "..."`
scripts whenever judgment or adaptation helps:

```toml
[order]
description = "Run a formula on schedule or event"
formula = "my-formula"
pool = "maintainer"
trigger = "cooldown"    # cooldown | cron | condition | event | manual
interval = "1h"         # for cooldown; use schedule = "0 3 * * *" for cron
                        # use check = "..." for condition; on = "bead.closed" for event
schema = 1
```

## 4. Native Skills & Built-in Core Skills

- Place city-local skills in `marble/city/skills/<skill-name>/SKILL.md` with
  YAML frontmatter (`name`, `description`). Gas City automatically discovers
  them (`gc skill list`) and projects them into agent skill directories on
  `gc reload`.
- Built-in skills already available via the `skill` tool:
  - `core.gc-work` — finding, creating, claiming, and closing beads (`gc bd`)
  - `core.gc-dispatch` — routing work (`gc sling`, `gc convoy`, formulas)
  - `core.gc-city` — city lifecycle, config, reload, doctor
  - `core.gc-agents` — agents, sessions, hooks, nudges
  - `core.gc-mail` — agent/human mail (`gc mail`)
  - `core.gc-rigs` — rig management (`gc rig`)
  - `marble-self-expand` — ADR-0007 reach and active self-expansion
  - `simple-english` + `humanizer` — plain, natural, human-sounding English for all text written to Tao

## 5. Essential Native `gc` Commands (Copy-Paste Ready)

```bash
# Inspect config, formulas, orders, skills
gc config show
gc config explain
gc lint /srv/marble/city
gc formula list
gc formula show <name>
gc order list
gc order check
gc order show <name>
gc skill list

# Work & orchestration
gc ready
gc graph
gc converge list
gc bd list --status open --label marble-self --json
gc bd create --type task --label marble-self "<title>" --description "<body with Pass: id>"
gc sling <target> <bead-or-formula> --formula
gc convoy list
gc worktree list

# Communication, health, observability (Gas City edge)
gc mail inbox
gc mail send human -s "<subject>" -m "<body>"
gc events --limit 50
gc analyze
gc costs
gc dolt-cleanup
gc doctor
gc reload
```

## 6. Anti-Patterns to Avoid

- **Do NOT write a new `assets/steps/*.py` script** to parse JSON, match regexes,
  or auto-file beads when the `maintainer` agent can inspect the data directly
  and run `bd create` or fix the issue itself.
- **Do NOT add new `exec` orders** for tasks that require reasoning,
  investigation, or adaptation; use a formula order routed to an agent.
- **Do NOT add new `gc 1.5.1` workaround scripts** without checking whether
  upgrading `gc` or using a native `gc` config/flag solves it cleanly.
- **Do NOT bypass `gc worktree`, `gc mail`, `gc formula`, or `gc doctor`** with
  ad-hoc shell/Python reimplementations.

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
