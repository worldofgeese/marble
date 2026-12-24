# ADR-0003: Free inference providers for Marble through OmniRoute

## Status

Accepted 2026-11-30. Back-filled: this record is dated before ADR-0004, which
was committed first; no number was reserved, so 0003 stays. The owner review of
the privacy veto is closed: Tao chose option A on 2026-11-30, and "The privacy
veto: owner ruling" records it. Amended 2026-12-01: the facts in §1 and §2
are refreshed and §6 "Membership and order" records who decides each (beads
`home-manager-832c.10.18` and `home-manager-832c.10.20`). Nothing here waits
for a decision.

## Context

A maintenance pass runs its model steps on one model, chosen by
`marble/city/assets/steps/pick-model.py`. Until now that model came from
OpenCode Zen, with the NVIDIA catalog as a fallback. When Zen runs out of free
quota the pass either stalls in the provider's retry or ends with no change:
pass `ma-7j7cp` was stuck on "retrying in 22h" and a person had to move it.

The owner widened the source of models, quoted in the plan's SPEC:

> Also let's expand our free inference providers we pass between
> https://github.com/cheaper-inference/OmniRoute …

The rest of the owner policy bounds how that may be done:

> Guards should be implemented using native Gas City primitives not random
> shit we throw on top of it to restrict it. Agentic intelligence uber alles.

> We don't want to pin stuff except databases that require database
> migrations …

The earlier decision stands: fallback models must be free, and a key that can
send a bill is allowed only when code refuses every model that is not free
(Forgejo issue #211). The pick already treats a model as free when the
provider's own catalog reports no non-zero cost, not when its name says "free":

```python
not any((m.get("cost") or {}).get(k) for k in ("input", "output"))
```

(`pick-model.py:268-270`; an absent `cost` field counts as free.) This ADR
records the rule for that expanded set: which providers Marble may use for its
own runs, how the city expresses that choice natively, what happens when a free
model is unavailable, what may never reach a third-party free provider, and
when the rule is rechecked.

The facts it rests on are in `docs/research/omniroute/` (OmniRoute's free-tiers
guide and provider catalog, read 2026-11-24) and in SPEC §G. Three of them
shape the rule: OmniRoute reaches the free tiers of many providers from one
OpenAI-compatible endpoint and can hold a combo of free model ids only; its
`tos: "avoid"` flag is advisory, so an exclusion has to be explicit in our
config; and OpenCode Zen's free chat offers are tied to OpenCode's own client,
so Zen stays a direct provider rather than an OmniRoute connection.

## Decision

### 1. What Marble may run on, and what "free" means

Marble's own model work, the classify and apply steps, may run only on a model
whose provider catalog reports no non-zero input or output cost at pick time.
Cost metadata is the test; a model name, a tier label, a `:free` suffix or a
dashboard badge is not evidence.

A provider enters the allowlist only when all of these hold, as SPEC §G
requires:

- no payment method on file for the account Marble uses;
- no identity check;
- no billing account;
- its terms allow a personal proxy;
- it is not marked `tos: "avoid"` in the free-tier catalog.

Today the allowlist is the rows of `marble/city/assets/providers.json`, which
`assets/model_providers.py` reads and `pick-model.py` exposes as `PROVIDERS`
(ticket `home-manager-832c.10.16` moved it out of a Python literal). It holds
eight providers: OpenCode Zen, free ids only; the OmniRoute gateway, whose one
id is its `marble-free` combo; NVIDIA; Groq; Google AI Studio (Gemini);
Cohere; Kilo Gateway; and Cloudflare Workers AI, each with the model ids it
admits and a `why`. `providers.json` is the only place the ids are written.
The `whitelist` of `marble/city/opencode.json` is derived from it,
`omniroute-free.py --check-opencode` lints the checked-in config, and
`test_omniroute_free.py` fails when the two lists are edited apart (ticket
`home-manager-832c.10.8`). Ticket `home-manager-832c.10.3` connects the
providers that fill the combo. Which providers still need an owner sign-up
(ticket `home-manager-832c.10.4`) is a config decision recorded in that
ticket. Who decides membership and who decides order is §6, "Membership and
order".

Every provider after Zen is reached through the gateway (ticket
`home-manager-832c.10.23`, owner decision of 2026-12-01: keep every provider,
move the direct ones under OmniRoute). The pass mounts one inference
credential, the restricted key `factory_omniroute_api_key`; the key allows the
`marble-free` combo and, by the applier, each `PROVIDERS` id, so a single model
stays addressable as `omniroute/<provider>/<model>` and the combo still carries
the ranking. OpenCode Zen stays direct because the gateway has no `opencode`
provider; its free models need no key, so that route mounts nothing. The raw
provider keys and the dashboard password mount only into
`omniroute-admin@.service`, the oneshot Marble starts over her host shell to
apply the ranking and refresh the catalog, so a pass can re-rank the combo but
cannot read a provider key or open the dashboard.

A key that can send a bill, such as an OpenRouter key with credits, is still
allowed, because #211 allows it: only when the combo holds free model ids and
code refuses every id that is not free. `omniroute-free.py --check-free-only`
(ticket `home-manager-832c.10.3`) is that code; it exits non-zero when any
connection or combo model is off the allowlist.

When a free model stops being free or disappears:

- the next pick reads non-zero cost or no longer sees the id, and skips it;
  no new spending starts;
- a model that becomes paid while a session is already running surfaces as a
  quota or error; the stall order from ticket `home-manager-832c.10.6` moves
  the session to the next free id, and the pass records the quota blocks;
- removing the id from its `assets/providers.json` row is a config edit made
  when the drop is noticed; the `whitelist` and the combo are derived from it. No run is approved, and no code edits the
  allowlist by itself.

The order of the `providers.json` rows is a starting point, not a pin. The
combo's order comes from the evidence ranking (§6); a new probe result changes
that order through the ranking's evidence, not through an ADR amendment.

### 2. The choice is city config; a run is never approved

The decision lives where Gas City and the city already keep it:

- `[workspace] provider` and `[providers.*]` in `marble/city/city.toml`;
- the provider block, API key file and `whitelist` in
  `marble/city/opencode.json`;
- Gas City's native `option_defaults` for a per-agent or per-pool option that
  is not the model (the city sets no model default on purpose);
- the formula step that reaches a runner or a maintainer.

There is no new policy engine, wrapper or Python veto that judges whether a
provider deserves to be used. `assets/providers.json` is a data table and
`omniroute-free.py --check-free-only` is a config lint; both are accepted as
they stand, and neither gates a run. The city deliberately passes no `--model`
(issues #159 and #211), so OpenCode reads `/srv/marble/model`, which the pick
writes. The allowlist is therefore the city's own config: the OpenCode
whitelist, the `marble-free` combo membership, and `PROVIDERS`.

The NVIDIA ids used to be written twice, in `opencode.json` and in `PROVIDERS`.
Ticket `home-manager-832c.10.8` removed the second copy: the OpenCode
`whitelist` is derived from `PROVIDERS`, the lint above compares the checked-in
file with that derivation, and a unit test fails when either list is edited
alone. `opencode.json` stays a checked-in file because OpenCode reads it at
startup; it is validated, not generated.

Approval of a run is not a gate. A pass that finds a free model starts on it
and reports afterwards. No person approves a model or a provider for a run, and
no Sign-in request stands between a free model and the pass.

### 3. No cheap model available: the pass fails, it does not pay

If no provider lists an allowlisted free model, the pick records a
`no-free-model` failure on the pass's root bead, sends one Notice, and the next
scheduled pass tries again; nothing changes. If models are listed but every
probe fails, the pick records `model-temporary` or `model-rejected` and sends
no message: the next pass is the retry. There is no fallback to a paid model
and no fallback to a named model that is not on the allowlist. That is #211
restated for the gateway.

Marble reports cost as a property of the run, without inventing a price:

- `marble.model` on the pass's root bead holds the model id used; the provider
  is only that id's prefix, and it appears nowhere else in the record;
- `marble.model_quota` holds a JSON map of all unexpired quota blocks and their
  expiry;
- `marble.model.served` names the upstream the gateway said it answered with,
  and `model-proof.json` in the pass dir keeps that evidence; a pass that went
  straight to Zen, the one provider not reached through the gateway, has neither;
- the count step reports the pass's total model requests, its busiest minute
  and the day's total (`marble.model_requests`,
  `marble.model_requests_peak_minute`, `marble.model_requests_today`);
- Report prints `marble.model` for the pass.

A pass's inference cost is then "zero by catalog", evidenced by the zero
input/output cost read at pick time and by the provider being on the allowlist.
If a provider charges anyway, that is a guard failure: a bead, not a budget
line.

### 4. What never goes to a third-party free provider

Marble may send only what the stack already publishes: `openclaw-config`
content, the public commands it runs, and the text of its own step. Its prompts
carry no secrets, which is what makes prompt-logging providers tolerable at all
(SPEC, Risks).

Never sent to a third-party free provider:

- secret values: API keys, tokens, JWT and database passwords, `.env` contents,
  Podman secret contents;
- customer or user data, and anything from a service's database;
- repository or host credentials: Forgejo tokens, SSH keys, Tailscale material,
  the host's credentials;
- any content that is not already in the repository.

Enforcement is by routing, not by guessing at text. Work that touches those
categories is not a model step at all: `prepare`, `plan`, `deploy` (whose check
runs inside the same script) and the other mechanical steps run as scripts on
the runner, which has no model (`gc agent-script`, `lifecycle = "one_shot"`), or
run on the local trusted path. Only `classify` and `apply` have a model. Secrets
reach containers as mounted Podman secrets and are never interpolated into a
prompt. The maintainer's prompt forbids paid models and hand-editing the city,
but states no secrets rule today; that rule is an operator rule in the fleet
runbook, and `AGENTS.md` says where secrets live. A new step that needs a model
and touches any category above needs an amendment to this ADR; a prompt tweak is
not enough.

This is a boundary on steps, which is a native Gas City shape: a step either
has a model or it does not.

### 5. Review and renewal

Recheck this decision monthly, and earlier when a provider changes its terms or
pricing:

- run the free-only check against the live connections and combo;
- re-read the catalog's cost metadata and the `tos` list for every allowlisted
  provider;
- run the qualification probe for each listed id and record the result;
- record the refresh as dated research under `docs/research/` and as a bead.

A change to the allowlist (add or remove a provider, allow a billing key,
loosen the boundary in §4) needs a dated entry here with its evidence: the
catalog cost metadata, the relevant terms, and a probe result. A config edit
alone is not a decision.

Nothing here adds a pin. OmniRoute runs from its published image with
`AutoUpdate=registry`, and Gas City and its packs stay on the latest upstream
commit, as the owner policy requires. The `# marble-hold: opencode <2` line in
`marble/Containerfile` is a separate, bug-linked hold (gascity issue #8161),
not a version pin this ADR introduces.

### 6. Membership and order (amendment, 2026-12-01)

Two things decide which model a pass runs on, and each has one owner.

- **Membership is `assets/providers.json`, edited by a person.** A model may
  be picked, enter the `marble-free` combo or be allowed by the restricted key
  only when its provider row admits it (a listed id, or `models: null` for a
  provider whose keyless catalog lists only free models). Adding or removing a
  member is the allowlist change §5 describes: a dated entry here with its
  evidence.
- **Order is the evidence ranking.** `assets/model_rank.py` (ticket
  `home-manager-832c.10.11`) orders the members by evidence: a person's
  `human_pin` in the pass's `tiers.json`, then a cited number in
  `assets/model-rank.json`, then a tier a pass classified with a reason, then
  unranked in catalog order. It writes
  `/srv/marble/state/models/model-ranking.json`, and
  `omniroute-free.py --apply --ranking …` writes that order into the combo.
  Changing the order is a change of evidence, never an ADR amendment.

The ranking orders only; it never adds a member (ticket
`home-manager-832c.10.18`, option (b), implemented in `ca4f838`). A model it
ranks that `providers.json` does not admit stays in the ranking's `models`
with `admitted: false`, is listed under `not_admitted` with its reason (its
provider is not admitted, or the provider is admitted but not that model), is
never the head and never enters the combo; Report and the model-rank step name
it. That listing is how a person learns that a model may be worth admitting.
Options (a), membership derived from a zero-cost catalog entry, and (c), the
ranking filing a request to admit a model, were not taken: each lets something
other than a person decide membership, which needs an owner amendment of this
section.

## Consequences

- A single provider's quota no longer stops a pass for a day. The pick has more
  free ids to try, and the stall order can move a live session.
- More providers means more churn: free tiers change cost, limits and terms
  without notice. The monthly check and the Notices are the cost of that.
- Zero-cost verification is only as good as the catalog. An entry without a
  verified hard stop means "not established", so a provider can start billing a
  key that was free; the free-only check and the monthly recheck are the guards,
  and a billing key is only reachable behind ids the code allows.
- Probing costs requests: one short one per candidate before every pass (the
  pick asks for the single word `OK`), and one classify-sized request per listed
  id in the monthly qualification. Both are cheaper than a pass that dies at
  the first step.
- Some providers log prompts or train on them. Marble accepts this only because
  its prompts carry no secrets, and §4 keeps it that way by routing, not by
  trust. Tao accepted it on 2026-11-30; see "The privacy veto: owner ruling".
- Free capacity can be zero. The pass then ends with no change and says so; the
  schedule stays intact.
- No deployment follows from this ADR. It is a rule for the city's config, and
  the tickets that change that config carry their own gates.

## The privacy veto: owner ruling (2026-11-30)

Tao chose option A. Prompt-logging and prompt-training providers may receive
repository content, under the boundary the SPEC sets and §4 already enforces. The
ruling names the providers a sign-up would connect: Google AI Studio and the
Gemini free tier, which retains prompts and may train on them; Groq; Cohere's
trial; NVIDIA NIM, whose terms differ between model cards; Cloudflare Workers
AI, which neither trains on nor retains prompts on its free tier; and GitHub
Models. Marble may send each of them repository content, because repository
content is not a secret. No provider is added or removed here: the ruling
decides what may be sent, not which free ids the pick tries.

Two hard lines are normative. The ruling does not soften either.

1. **Repo content only.** A model prompt may carry repository content -- source,
   documentation, a diff, the text of an issue -- and nothing else. No secret
   value, no Podman secret, no Forgejo, npm or API token, no SSH key and no
   host credential may ever be resolved into prompt text. This is the existing
   `gc agent-script` boundary stated as a rule, not as a preference.
2. **Sensitive material never leaves.** Anything genuinely sensitive -- a
   secret value, a key, the contents of an ignored `.env` or `.ops-secrets/`
   file -- is handled by a local one-shot (`gc agent-script` with a local
   model), never by a third-party gateway model. §4 already routes that way,
   and line 1 does not relax it. A prompt that carries no secrets is what makes
   a logging provider tolerable; a prompt that would resolve one never leaves.

Both alternatives were refused. Option B, keeping only providers whose terms
forbid training on and logging of prompts, removes Gemini, Groq and Cohere and
makes a quota stop more likely -- the failure mode that stalled pass `ma-7j7cp`.
Option C, keyless and permissive providers only, removes every sign-up provider,
including the ones the owner has just created for ticket
`home-manager-832c.10.4`.

The ruling is policy; `marble/city/tests/test_prompt_privacy.py` is the part of
line 1 that can be checked rather than trusted. It fails when a file that
becomes a prompt carries a construct that resolves a secret value. Bead
`home-manager-9y8u`, which asked the question, records the ruling and this
change. The test reads only the static files that become a prompt. Tool output
that enters a prompt at run time is not covered by it: that part of line 1 rests
on the agents' behaviour and on the journal signal of secret-resolving commands
(ticket `home-manager-832c.10.19`).

## Amendment (2026-12-19): the shepherd runs on OpenCode Go

Tao accepted this on 2026-12-19 in "What does the hourly shepherd see and own?" (openclaw-config #1095). It is an exception to §1 and §3 for one agent. The free-only rule stays for everything else.

### What changes

- The hourly shepherd runs on a paid model: DeepSeek V4.1 Flash 1214, through Tao's OpenCode Go subscription. The shepherd is the standing agent that makes a model-led round over the homelab every hour (ADR-0014).
- OpenCode Go is a flat-rate subscription ($10/month for Go). It sends no bill per call. It charges beyond the flat rate only if **Use balance** is turned on, and that setting stays off, so the credential cannot send a bill. That is why this amendment is needed: until now this ADR said nothing is paid for.

### How the paid model is kept apart

- Signing OpenCode in to Go stops that install from using free Zen with no key. So the shepherd is its own Gas City agent with its own environment: its own `XDG_DATA_HOME`, where the sign-in is stored, and its own `OPENCODE_CONFIG`. Agents can already set `env`, as in `marble/city/agents/scout/agent.toml`.
- The Go credential is a Podman secret mounted only for the shepherd.
- Every other agent keeps the shared data folder with no key, so Zen stays free for them.

### Fallback

When Go's usage limits run out, the shepherd falls back to the free `deepseek-v4.1-flash-free` on OpenCode Zen. That fallback follows §1: a free model by catalog.

### What does not change

- Free models remain the rule for every other agent and step, including fault agents and passes.
- There is no paid fallback for fault agents for now (Tao, 2026-12-19).
- In Council, only the shepherd's calls use Go. The other members use free models.

### Before the shepherd is built

- Check Go's usage limits against 24 rounds a day plus Council calls (#1095). All paid Go models share one allowance: the 5-hour limit is 20% of the month's allowance, and the weekly limit is 50% (https://opencode.ai/docs/go/).
- Select **Global** under Regions in the workspace's Settings › Privacy, or DeepSeek V4.1 Flash 1214 is blocked.
- Confirm **Use balance** is off on the Go subscription page.

### Checked when the shepherd was built (2026-12-19, #1108)

- Limits. Go gives $100 of list-price usage a month (the models API's `go.monthly_usage`). The 5-hour limit is 20% of it and the weekly limit 50%. DeepSeek V4.1 Flash 1214 costs $0.15 per million input tokens, $0.003 cached and $0.60 output. A round of about 30k input and 5k output tokens costs about $0.01-0.03, so 24 rounds a day use about 11-22% of the month. The allowance is shared with OpenClaw main and Hermes, so the fallback below is expected to be used some weeks.
- Region. A test call to `opencode-go/deepseek-v4.1-flash` worked (billing source `go`), so Global is selected.
- Use balance. It cannot be read from the API. Tao confirms it is off on the subscription page.
- Free Zen. A Go sign-in under `opencode-go` in OpenCode's auth.json does not stop the same install from using `opencode/deepseek-v4.1-flash-free` with no key (tested in the marble container on OpenCode 1.19.6). The shepherd still has its own data folder, so no other agent can use Go by mistake.
- Where the key is. The Podman secret is mounted into the marble container as `/run/secrets/opencode_go_api_key`, where every agent in it could read it. Only `marble/city/assets/shepherd.py` reads it, into the shepherd's data folder (`/srv/marble/shepherd/data`), and only the shepherd's `opencode.json` selects a Go model.
