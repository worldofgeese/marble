# ADR-0006: How Marble may file requests against itself

## Status

Accepted 2026-11-30 by owner ruling. This record was drafted "Proposed" earlier
the same day for bead `home-manager-832c.13.1` with a rate limit, a class
allowlist and an approval gate. The owner reversed that direction;
"The owner's ruling" below is the decision, and "The rejected shape" keeps the
draft's four limits with the reason each was refused. None of them is in force:
this record adds no cap, no allowlist, no order and no approval step, and the
one piece of machinery it does add — the Report line — reports, it does not
gate.

## Context

Marble already files issues; it just never files one about its own behaviour,
because nothing tells an issue apart from the owner's request.

**How an issue is filed today.** `survey.py` turns a new log pattern into an
issue: `LABEL = "log-pattern"` (`marble/city/assets/steps/survey.py:39`), the
label id is looked up and the step fails if the label is missing (`:332-335`),
and the body is built by `issue_for()` (`:307-318`), which ends with a marker
the step owns, `<!-- marble-pattern: <id> -->`, before `forgejo("POST",
f"/repos/{REPO}/issues", ...)` (`:358`). That is the pattern to copy: a label
for selection plus a body marker for idempotence.

**How a request is recognised today.** `marble/city/orders/marble-request.toml`
is a native `condition` order whose check is `python3 assets/order-check.py
request` with `check_timeout = "60s"`, and `request.py` works the oldest open
issue matching `?state=open&type=issues&labels=marble&created_by=kypris`
(`marble/city/assets/steps/request.py`). `order-check.py` holds the matching
rule in prose: only Tao's account opens requests, and anyone else's issue is
never a request, labelled or not; its `REQUESTER` is `kypris` and its query is
`labels=marble&created_by={REQUESTER}` (`marble/city/assets/order-check.py:34`,
`:66`).

**The author signal cannot separate them.** Marble's Forgejo token *is*
`kypris`. An issue Marble files carries the same `created_by` as one the owner
files, so an issue Marble created is indistinguishable from the owner's request
by every signal the request lane currently reads. If self-filed work reached
that lane, the check that authorises the owner would authorise the agent. That
is why self-filed requests carry a label of their own — not to keep Marble out,
but so that "who asked for this" is a fact on the record rather than an
inference from a shared credential.

**What constrains a change once it is worked.** `plan.py` carries `NEEDS_BACKUP
= {"migration", "deletion"}` (`:50`) and drops such a change unless
`backup_proof()` returns a path (`:162`); it caps changes per pass at
`MAX_CHANGES = 3` (`:40`, `:177`). `deploy.py` drops a change that "made no
commit, touches another agent's claim … or breaks a guard: a removed health
check, a deleted test or watchdog file, a file outside the change's files, or a
commit that isn't Marble's own for this change", and only then "pushes to main
as Marble" (`deploy.py:1-27`, `:118-130`, `:625`).
`marble/city/formulas/maintenance-pass.toml:151` lists the
change classes — `log-noise, docs, config, security, secret, suppression,
restart, hold, version-bump, migration, deletion, factory`. These are the guards
this decision leans on instead of building a permission.

**What the Report claims today.** `report.py` derives its "Limits widened" lines
from `limits.json` (`report.py:246-273`, landed with beads
`home-manager-xv3t` and `home-manager-56oy`), so a pass that widened a limit
cannot print that it did not.

## Decision

### 1. Marble may file a request against the factory, freely

Any pass may open a bead about the factory — a guard that did not fire, a hold
that should lift, a limit that binds, an ADR the code no longer matches. There
is no rate limit, no class allowlist and no approval before filing. A pass that
finds three things files three beads; a pass that finds nothing files nothing.
The thing worth protecting is Marble's judgement about what to record, not the
owner's inbox: an unrecorded finding is lost, and a recorded one costs a line in
the Report.

### 2. What is filed is legible, not gated

Every self-filed bead carries:

- the label `marble-self`, so it can be listed as a set;
- in its body, the pass id that filed it (`gc.root_bead_id`), so the record
  points at the pass that saw the problem;
- the evidence — the commands run, the paths and the observations, quoted;
- what the filing proposes to change.

`marble-self` needs no permission and no city change: labels are free-form in
`bd` (`bd label add`, `bd create --labels`) and nothing in
`marble/city/city.toml` or the city's bead policy restricts label names. The
factory creates the label with the first bead it files. A bead whose body
carries the pass id is the only proof of ownership needed; `created_by` is
`kypris` for both author and agent, so it proves nothing.

### 3. Marble may work what it filed, under the same guards as anything else

A self-filed bead is a request for a pass, not a permission slip. Working it
goes through the existing lane — plan, guard, deploy, settle, undo — with the
same `NEEDS_BACKUP` rule for a migration or a deletion, the same `deploy.py`
guard refusals, and the same revert path a failed check already uses. No
self-filed change takes a shortcut, and no new lane is created for it by this
record. Which pass picks up a self-filed bead is a scheduling question the
tracer `home-manager-832c.13.2` answers in the machinery; it is not a policy
question and does not change this decision.

### 4. Two invariants, because they are about truth

1. **Marble never edits its own evidence to hide a failure.** A bead's body, a
   pass's `opened.json`, a change's plan and a Report line are records. A
   correction is appended and labelled as a correction; the original stays.
   A pass that failed and erased the trace has broken the audit trail, which is
   the only thing this ADR asks Marble to keep.
2. **Anything a pass does to a guard, a hold, a limit or an ADR is named in that
   pass's Report.** The owner reads the Report; it is not a place to audit
   later. This includes a self-filed change that edits `deploy.py`'s guards, the
   change-class list, a hold's lift condition, a limit's value or an ADR: the
   change's own line says so, and it is a visible decision rather than a silent
   one. Narrowing a guard is allowed; doing it quietly is not.

### 5. Escalation is not a gate

> **Amended by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: Marble now holds owner-equivalent credentials (site-admin Forgejo, sudo on loving-kypris, mother and Paphos), so "a credential or account only the owner holds" covers only what she still cannot reach herself. Access she grants herself is named in the Report under invariant 2.

When Marble cannot decide — a database migration with data risk, a deletion, a
credential or account only the owner holds — it files the bead with its evidence
and says in that pass's Report that the decision is the owner's. The pass does
not stall, and no approval step stands between the finding and the record. The
owner's answer is a comment on the bead, and the next pass that works it reads
the answer the way it reads any other request.

### 6. The Report says what the pass filed

`report.py` already names the Forgejo issues a pass opened for new log patterns.
It gains one line for beads the pass filed about the factory, derived from the
bead store rather than asserted: the pass queries `bd` for beads labelled
`marble-self` whose body carries its pass id, and prints the count and ids
(`SELF_LABEL`, `self_filed_line()`). A pass that filed nothing prints nothing.
The line is a record of the filing, not a check on it: it cannot refuse, delay
or approve anything.

## The owner's ruling (2026-11-30)

> We're trying to empower Marble, not protector ourselves from her. We trust she
> knows what to do.

The ruling reversed the draft in this ADR. Marble files what it judges worth
filing, works it under the guards every other change uses, and tells the owner
what it did. Trust is the default; the audit trail is what makes the trust
checkable after the fact rather than a gate in front of it.

## The rejected shape

Four limits were drafted earlier on 2026-11-30 and none is in force. Each was
refused for the same reason, stated here in the owner's terms.

- **One self-filed request per day, at most two open.** Refused: a cap is a
  guess at a pace imposed from outside. A pass that finds a real defect on
  Monday and cannot record it until Tuesday has been made less useful by the
  rule, and the cap teaches Marble to triage by rationing rather than by
  judgement. Nothing about the guard path gets safer because the bead waited.
- **An allowlist of change classes (`log-noise`, `docs`, `config`, …).** Refused:
  an allowlist is a permission system that pretends to be a safety rule. The
  classes that were excluded — `migration`, `deletion`, `factory` — are already
  guarded where it matters: `NEEDS_BACKUP` refuses a migration or deletion
  without a backup, and `deploy.py` refuses a change that breaks a check. A
  class list would add a second, weaker opinion in front of guards that already
  work, and it would stop Marble from even recording the class it is best placed
  to notice.
- **No declared file under `marble/`.** Refused: this is the draft limit that
  contradicts the invariant it was meant to protect. Invariant 2 exists because
  Marble *may* touch a guard, a hold, a limit or an ADR — and must say so. It
  cannot both be trusted to repair the factory and be forbidden to edit the code
  that judges it, because those are the same files. What is required is that the
  Report names it.
- **An approval gate before a self-filed bead is worked.** Refused: the guards
  are the mechanism, not a permission. A second order, a "seen by a person"
  step or a separate queue would put a human in the path of every improvement
  and make the tracer prove a gate rather than prove a shipped change.

## Consequences

- Marble can propose work on itself, and work what it proposed, without being
  able to do it silently. The record — label, evidence, pass id, Report line —
  is where the owner sees the proposal and where anyone later checks whose it
  was.
- The Report's self-filed line is the whole visibility mechanism. If a future
  change stops printing it, the owner loses the one place imperfections are
  named, so `test_report.py` pins both the label and the line.
- Trust is now load-bearing in a way a cap was not: a pass that files twenty
  beads will produce twenty lines, and the answer to that is Marble's judgement
  plus the owner's comment, not a limiter. If that turns out to be wrong, the
  reversal below is one `bd` query and one constant.
- The guard path does more work than the draft assumed. A self-filed change to
  `deploy.py`, a limit or an ADR is allowed, so invariant 2 is the only thing
  standing between a quiet narrowing and the owner seeing it. It is enforced by
  reading the Report, not by code; there is no check that can prove a line was
  written honestly, which is why the evidence invariant is stated as a rule.
- Until 2026-12-01 the issue history mixed the owner's requests and Marble's by
  author, because the token was `kypris`. Since then Marble writes to Forgejo as
  its own user `marble` (bead home-manager-832c.12.10), so `created_by=kypris`
  excludes Marble's issues natively; the earlier history keeps the mix and the
  label keeps it distinguishable, and the Forgejo timeline cannot be rewritten.
- Invariant 1 has copies off Marble's volume (bead `home-manager-832c.12.12`).
  Forgejo branch protection `main` on `kypris/openclaw-config` (2026-12-01)
  refuses a force-push and a deletion of `main` from everyone, admins included
  (`apply_to_admins`), while any account with write — `kypris`, the factory
  token, `marble` — still pushes normally; nothing about what Marble may change
  is gated. Every request on mother is a `marble-ro` journal line there. Pass
  records and the city's beads are in nightly Zerobyte snapshots on mother
  (AGENTS.md, "Backups"). Marble's Zerobyte API key can still forget those
  snapshots; the copy no Marble credential reaches is a mother-side Btrfs
  snapshot, which is the owner's call (bead `home-manager-832c.12.12.2`).

## How the owner reverses it

- Stop trusting a specific filing: comment on the bead, or close it. The pass
  record of it stays for audit.
- Stop a whole class of filings: say so in a comment or a new ADR. There is no
  limiter to unwind, which is also the cost of this decision.
- Undo a shipped self-improvement: it is an ordinary change, so it reverts
  through the same lane that shipped it: the undo step
  (`marble/city/assets/steps/undo.py:12-15`) reverts the commits by their
  `Marble-Change:` line when the settle check fails.

## Amendment 2026-12-01: one intake for both trackers

Decided by a fleet worker under the owner's standing autonomy (bead
`home-manager-832c.13.3`), within §3 above: §3 said a self-filed bead goes
through the existing lane but nothing read the city's beads, so `ma-gikj4`
waited unworked. Three shapes were weighed:

- (a) mirror each `marble-self` bead to a Forgejo issue — refused: a second
  copy of every record, and Marble's issues are no longer `created_by=kypris`
  (bead `home-manager-832c.12.10`), so the mirror would need a second rule to
  be read as a request anyway;
- (b) import Forgejo requests as city beads — refused: the owner files through
  OpenClaw on Forgejo and reads answers there, and an import step is a
  migration with its own failure modes;
- (c) **both feed the one condition order, chosen.** `assets/intake.py` is the
  single matching rule: an open `marble` issue that kypris opened, or an open
  bead labelled `marble-self` that is not a workflow root. `order-check.py
  request` comes due for either, `steps/request.py` takes the oldest of both by
  creation time, and `report.py` answers on the source it came from (a Forgejo
  comment and close, or `bd comments add` and `bd close`). Same `MAX_TRIES`,
  same plan/guard/deploy/settle/undo lane, same Report; no migration, no
  mirror, no new order. The root's `marble.request` is the issue number or the
  bead id.

A bead stays `open` while a pass works it (the pass's comment says it took it),
so a pass that is cut off leaves it waiting for the next run, as an issue does.
`tests/test_request_intake.py` pins that a `marble-self` bead alone makes the
request order due. This adds no gate: §5 still holds — a bead that waits on the
owner is worked like any other, and its answer says the decision is the owner's.

## What this record leaves to the tracer

`home-manager-832c.13.2` proves one self-filed improvement end to end: file,
pick up, guard, deploy, Report. How a self-filed bead is scheduled into a pass
is machinery that tracer decides; this record fixes only what a self-filed bead
is, what it must carry, and what the Report must say.
