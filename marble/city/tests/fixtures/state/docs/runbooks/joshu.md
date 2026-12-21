# Runbook: Joshu

> Joshu box stack, docktail dual tailnet services, ArozOS account setup, gbrain/Hermes chat chain, and Hindsight.

---

## Joshu (box stack, adapted from upstream compose)

Self-hosted Joshu OSS as quadlet `joshu.service`. Upstream ships Docker Compose
only ([docs/self-host.md](https://github.com/db-aeon/joshu-oss/blob/main/docs/self-host.md));
this is a deliberate adaptation, not a port. Image follows
`ghcr.io/db-aeon/joshu-oss:latest` with `AutoUpdate=registry` and `Pull=newer`
(moved off the `0.1.65` pin on 2026-11-13; latest and 0.1.65 were the same
`c0601f49c0a4` digest then).

| | |
|---|---|
| ArozOS desktop | `https://joshu.hound-celsius.ts.net` · local `:18787` (container `:8787`) |
| Workspace + VNC | `https://joshu-vnc.hound-celsius.ts.net` · local `:18788` (container `:8788`) |
| Health | `GET /joshu/api/instance/health` |
| Chat | `POST /joshu/api/hermes-chat/stream` (SSE) |
| Docktail | `joshu` (:8787) + `joshu-vnc` (:8788) |

### TWO tailnet services from ONE container (docktail numbered labels)

DockTail supports multiple Tailscale services per container via **numbered labels**
-- no sidecar needed. Documented under "Multiple Services From One Container" at
<https://docktail.org/llms-full.txt>:

```
docktail.service.enable=true
docktail.service.name=joshu          docktail.service.port=8787   # primary
docktail.service.1.name=joshu-vnc   docktail.service.1.port=8788 # indexed
```

Each indexed service needs its own `name` and `port`. Per-index overridable keys:
`name`, `port`, `service-port`, `protocol`, `service-protocol`, `path`,
`proxy-protocol`, `description`. Tags and network settings inherit from the primary.

Do NOT conclude the label schema is flat by grepping the docktail binary's strings
-- the indexed form does not appear as a literal there. Read the docs
(`README.md` -> `https://docktail.org/llms-full.txt`) instead.

### Which UI is which (they are NOT alternatives)

- **ArozOS (`joshu`, :8787)** is the OS shell and the primary hostname. It hosts 9
  Joshu subservices and ~20 desktop shortcuts that exist NOWHERE else: File Brain,
  Memory (Hindsight viewer), Schedules, Connectors, jTerm, jMail, jNotes, jMovie,
  jWhiteboard, Telephone, Safety. Verified: `/joshu/memory`, `/joshu/file-brain`
  and `/joshu/hermes-admin/` all **404 on :8788** -- the workspace cannot reach
  them. **Has a login** (`tao@linux.com`).
- **Workspace (`joshu-vnc`, :8788)** is the chat UI plus an embedded **Camofox
  browser streamed over noVNC** (`ENABLE_VNC=1`, `NOVNC_PROXY_TARGET=127.0.0.1:6080`,
  1024x768). It is a *browser* view for watching/taking over the agent's browsing,
  not a desktop. `/joshu/novnc` serves 200. **NO AUTHENTICATION** -- anyone on the
  tailnet can open it, chat, and drive the browser.

ArozOS cannot simply be disabled: `HERMES_WRITE_SAFE_ROOT` and `terminal.cwd` both
point into `/var/lib/arozos/files/users/<owner>/Desktop`, so it is the filesystem
Hermes writes to and gbrain indexes.

ArozOS behind Tailscale's TLS proxy was verified before repointing: it ignores
`X-Forwarded-Proto`, but its redirects are relative and its session cookie is
`ao_auth ... Path=/; SameSite=Lax` with **no Secure flag**, so it survives the proxy.

Any NEW service (e.g. `svc:joshu-vnc`) needs approval in the Tailscale admin
console, and its port list must include `tcp:443`, or the node shows it advertised
while the console reports "required ports missing".

### Single-container deployment

The full reasoning is in the quadlet's header comment. Summary:

- **No `network_mode: host`.** Three of Joshu's ports are already taken here:
  `8788` seekarr, `8642` hermes, `9119` hermes-dashboard. Joshu's components talk
  over `127.0.0.1` *inside* the container, so a bridge network preserves that and
  isolates the port space. `HOST=0.0.0.0` is then required for `PublishPort`.
- **Internal Caddy.** The single container routes HTTP on port 8080, published only
  on host loopback port 18080. Docktail retains the existing desktop and workspace routes.
- The self-hosted box has no control plane; web voice remains disabled.
- **No code bind mounts.** Upstream binds ~20 repo paths for git-pull-without-rebuild.
  We have no clone, and its own comments warn an empty host dir SHADOWS the baked
  asset ("Research 400 / Caddy 502 on first boot"). All of them verified present
  inside 0.1.44. Image owns code, volumes own state. The nightly
  `podman auto-update` follows `:latest` (`AutoUpdate=registry`), and `Pull=newer`
  refreshes the stale local `:latest` tag on start. The startup command derives
  `JOSHU_RELEASE_VERSION` from the image's `dist/.release-provenance.json`. If a
  release requires a data migration, migrate the volume before restarting. 0.1.46 moved Hindsight's Postgres
  from 15 to 17; the 2026-11-11 upgrade migrated `openclaw_joshu_postgres` with the
  documented dump/initdb/restore.
  The PG15 directory is kept in the volume as `data.pg15-backup`, and volume tarballs
  are in `~/backups/joshu-0.1.44-20261111T073146Z/`.
- **A stale key in `/root/.hermes/.env` beats the podman secret.** `vps-start.sh` loads
  `$HERMES_HOME/.env` over the container environment, then writes the result back. A revoked
  `OPENROUTER_API_KEY` in that file therefore survives every restart (2026-11-11: skill merges
  failed with OpenRouter 401 "User not found"). After rotating `openrouter_api_key`, delete the
  `OPENROUTER_API_KEY=` line from `/root/.hermes/.env` and restart `joshu`.
- The legacy gbrain source `j-mud-at-homunculi-studio` (9 pages from the old
  mud@homunculi.studio Desktop) was removed on 2026-11-11 at the owner's request.
- Joshu's Hermes has `NVIDIA_API_KEY` and `COPILOT_GITHUB_TOKEN` for the nvidia and copilot
  providers. It has no OpenCode Go key: Hermes 0.20.0, bundled in Joshu 0.1.65, does not send
  `x-opencode-session`, so Go answers HTTP 400. `openai-codex` needs `hermes auth` (device login).
- **`AutoUpdate=registry` + `Pull=newer`.** Joshu follows `:latest`; its version
  comes from the running image. Review release notes for migrations and check component
  capabilities as well as overall health after an update.

### The gbrain -> Hermes -> chat dependency chain (READ BEFORE DEBUGGING CHAT)

If `hermes: ok=false` and `hermes-chat/status` never answers, **the cause is almost
certainly gbrain, not Hermes.** The failure is remote from its symptom:

1. `start-gbrain.sh` exits 1 at its `has_embedding` gate with
   `[gbrain] missing embedding API key`.
2. `dist/mcpDependencyHealth.js` lists gbrain MCP as **`required: true`**, so
   `waitForJoshuMcpDependencies()` never returns `allReady`.
3. `hermesApi.prepareGatewayAfterMcpBoot()` throws
   (`MCP HTTP dependencies not healthy after boot wait`).
4. Joshu's supervisor (`node dist/server.js`) then **SIGTERMs a Hermes gateway that
   had already bound `:8642` successfully** -- roughly every 60s, forever.

`gateway.log` shows the giveaway: clean startup, `api_server listening on :8642`,
then `Received SIGTERM as a planned gateway stop`. Hermes is fine; it is being
killed. Fix gbrain and chat starts working.

Two DIFFERENT keys are needed, and they are not interchangeable:
- `VOYAGE_API_KEY` does the actual embedding. gbrain treats voyage as first-class
  (`src/core/ai/gateway.ts` defaults the auth env to it).
- `start-gbrain.sh`'s gate does **not** know about voyage -- it only accepts
  `OPENAI_API_KEY` / `HINDSIGHT_API_EMBEDDINGS_*` / `ZEROENTROPY_API_KEY`. An
  OpenAI-compatible key must ALSO be present purely to pass that check. OpenRouter
  serves a real `/embeddings` endpoint, so the OpenRouter key satisfies it honestly
  rather than with a dummy value.

Both come from the shared podman secrets `voyage_api_key` and
`openrouter_api_key`. Rotate the podman secret, then restart openclaw-gateway,
spacebot and joshu (see "Shared credentials" above).

### JOSHU_AROZ_USER is required but undocumented upstream

`deploy/.env.vps.example` does **not** list it (it appears only inside a Composio
comment). Without it, `vps-start.sh` takes the `bootstrap-joshu-files.sh` branch
instead of `rebind-gbrain-owner.sh`, and every file op logs
`JOSHU_AROZ_USER is required on VPS ... gbrain/Hermes file paths unavailable`,
leaving gbrain and Hermes with no file root. It identifies the ArozOS file owner;
it is not necessarily the login account.

### Owner identity in single-container mode

`JOSHU_AROZ_USER` **cannot** be set via a quadlet `Environment=` line. `vps-start.sh`
(~line 67) does:

```bash
load_env_file "${HERMES_HOME}/.env"        # persistent volume
load_env_file "/etc/joshu/instance.env"    # intended override
```

`load_env_file` is `set -a; source <file>; set +a`, which UNCONDITIONALLY overwrites
the process environment. So precedence is the inverse of intuition:

```
quadlet Environment=   (weakest)
  -> clobbered by ~/.hermes/.env on the persistent volume
    -> clobbered by /etc/joshu/instance.env   (strongest)
```

Observed 2026-09-13: setting it in the quadlet DID reach PID 1's environ, and every
consumer still resolved the old owner. `rebind-gbrain-owner.sh` logged the stale
value, and `ensure-hermes-gbrain-mcp` then regenerated `~/.hermes/.env` and
`config.yaml` from it -- silently reverting hand edits to those files. Editing them
directly does not work; the source of truth must win the load order.

In single-container mode `/etc/joshu/instance.env` resolves to
`/data/secrets/instance.env`, and `~/.hermes/.env` resolves to
`/data/hermes/.env`. Both live in `openclaw_joshu_data`; the old host
`joshu-etc/instance.env` and separate Hermes and gbrain volumes are no longer
mounted. Do not use the old-volume cleanup procedure against the live box.

Changing the owner can invalidate derived paths. Back up the data volume, follow
the current upstream migration guidance, and verify gbrain, Hermes, and a chat
round-trip before considering an owner change complete.

### ArozOS account creation (no first-run wizard)

Current account: **`tao@linux.com`**, group `administrator`.

`JOSHU_AROZ_USER` creates the FILE ROOT, not a login. `ao.db` starts with zero users
and there is no setup wizard, no auto-admin, and no `-createuser` flag. Joshu's
`arozos-reset-password` can only RESET: its Go helper errors
`user %q not found (missing passhash/%s in ao.db)` when the key is absent.

Account creation needs arozos started with `-public_reg`, which `vps-start.sh:924`
does NOT pass. There is no env var to add flags, so this is a temporary process
swap, not a config change:

```bash
# 1. stop the running arozos (child of PID 1, NOT auto-restarted, so it stays down)
podman exec joshu sh -c 'kill -TERM $(ps -eo pid,args | awk "/[a]rozos-template\/arozos/{print \$1; exit}")'

# 2. relaunch with -public_reg added to the EXACT vps-start.sh:924 flag set
podman exec joshu sh -c 'cd /var/lib/arozos && nohup /opt/arozos-template/arozos \
  -port=8787 -disable_ip_resolver=true -hostname=Joshu \
  -tmp=/var/lib/arozos -root=/var/lib/arozos/files -public_reg >/tmp/aroz-reg.log 2>&1 &'

# 3. create the account -- the WEB register UI does not exist in this build
#    (/public/register/* 404s even with the flag on; the theme ships no assets).
#    Use the API endpoint directly. `group` is REQUIRED or you get
#    "Error. Missing 'group' paramter".
curl -s "http://127.0.0.1:18787/system/auth/register?username=<user>&password=<pw>&group=administrator"
# -> "OK"

# 4. RESTORE immediately, without the flag
podman exec joshu sh -c 'kill -TERM $(ps -eo pid,args | awk "/[a]rozos-template\/arozos/{print \$1; exit}")'
podman exec joshu sh -c 'cd /var/lib/arozos && nohup /opt/arozos-template/arozos \
  -port=8787 -disable_ip_resolver=true -hostname=Joshu \
  -tmp=/var/lib/arozos -root=/var/lib/arozos/files >/tmp/aroz.log 2>&1 &'

# 5. verify closed again -- MUST be false
curl -s http://127.0.0.1:18787/public/register/checkPublicRegister
```

A `joshu.service` restart also restores the correct invocation, since the patched
process is not persisted anywhere. Nothing in the image is modified by this
procedure, so an upgrade cannot revert it -- but equally, the `-public_reg` window
must be closed by hand.

Password changes afterwards use the supported path (the passhash key now exists):
```bash
podman exec joshu bash /opt/joshu/.image/scripts/arozos-reset-password.sh '<user>' '<new-password>'
```

### Hindsight is intentionally degraded

`JOSHU_HINDSIGHT_OPTIONAL=true` (upstream default) makes a Hindsight start failure
NON-fatal (`vps-start.sh` ~875). It wants Google embeddings/reranker credentials we
do not have, so `hindsight: ok=false` is EXPECTED and does not block `healthy:true`.
Long-term memory degrades; the box still runs and chats.

### Verifying chat end-to-end

`POST .../sessions` does **not** exist -- sessions are `GET` only; `stream` creates
one implicitly from `sessionId`:

```bash
curl -sN -X POST http://127.0.0.1:18788/joshu/api/hermes-chat/stream \
  -H 'Content-Type: application/json' \
  -d '{"sessionId":"probe","messages":[{"role":"user","content":"What is 17 times 23? Answer with the number only."}]}'
```

Expect SSE `status` -> `session` -> `delta` -> `done`. Use an arithmetic question,
not "say X" -- a wrong answer proves a real model round-trip failed, whereas an echo
prompt can pass without one. Verified 2026-09-13: returned `391`.

---
