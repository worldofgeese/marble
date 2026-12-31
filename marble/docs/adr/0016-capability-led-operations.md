---
status: accepted
---
# ADR-0016: Keep Gas City for execution and judge outcomes separately

The [decision map](https://paphos.hound-celsius.ts.net/kypris/openclaw-config/issues/1314)
and [implementation spec](https://paphos.hound-celsius.ts.net/kypris/openclaw-config/issues/1327)
record the owner decisions of 28 December 2026. A successful pass can leave a
capability broken. A failed pass need not interrupt anyone.

## Decision

Keep Gas City for dispatch, coordination and history. Preserve the guards,
worktrees, native update mechanisms, backups, undo path and external watchdog.
The owner deferred the Decapod integration in ADR-0015, not the repository
split or the other checks. Ship checked changes directly, verify the live
paths and revert on lost evidence, broken fallback or missed urgent alerts.
Do not wait through a trial period.

- Operations records observed impact and consumer evidence independently of
  service status. A recovery can leave the underlying problem open. A repeat
  observation is not another incident. A new episode needs evidence of the
  same cause before we count a recurrence.
- Engineering reviews prior attempts, upstream evidence and relevant
  playbooks. A plan or a model cannot declare its own change successful.
- Evolution compares behaviour against separately maintained expectations.
  An improved score is evidence, never permission to promote. Automated
  changes to the assessor, the observation probe or the named critical
  delivery and rollback controls require outside review.

This amends per-pass human delivery in ADRs 0006 and 0014. Retain the Report
and guard disclosures in operational history. Send the owner one weekly
summary, requested replies and consequential exceptions. Never suppress an
unknown alert merely because its subject resembles a routine report.

## What reaches the owner (31 December 2026)

A silent Telegram message still takes attention. Tdarr and factory results
use the same typed policy and private weekly history as maintenance reports.
The producer retains its own retry cursor until the record or mail succeeds.
Archive clean upgrade and rollback results, confirmed recoveries, a new
watch baseline, and short queue or worker progress delays. Escalate a
continuing delay after 24 hours from first observation. A missing baseline
caused by a damaged state file is not a normal start.

Tdarr counts held inputs and rejected outputs together. Only a full set of
new rows with the exact metadata-review code and confirmed staging guards
qualifies as routine. Send mixed, incomplete, unknown, health or verification
failures. Keep drift, approval, staged owner review, controller failure,
partial rollback and failed undo alerts. Unsafe or unknown acceptance and
staging settings, mismatched or unapproved plugins, held routes and storage
floor violations escalate on the first observation. Neither routing nor the weekly
summary can approve a plugin, accept media or resume the backlog.

## Engineering admission (29 December 2026)

A failed start during an update recovered before a speculative repair. Seven
commits later, the proxy used the original startup command. The interruption
was worth recording, not evidence for rewriting the proxy.

The native classify check now requires a separate justification for each
self-filed or scheduled change. Focus, text, labels, issue numbers inside a
plan, a model's report and a proposed shell command confer no authority.
Request intake records the pass and the digest of the exact owner request.
Direct Telegram requests must also match the authorized inbox's bead and text
receipt. Owner requests still go through every ordinary check. These receipts
protect against mistakes, not a compromised runner with write access to state.

- For repairs, map the activity to an independently maintained observer and
  target. The first is gateway forwarding: two failed host-side /readyz samples
  60 seconds to one hour apart, recovery exhausted (failed unit, no pending
  job), with no new activation or reboot. This measures local forwarding, not
  tailnet access. Recheck before fan-out and push. Preserve the independent
  post-attempt observation separately; it proves neither cause nor durability.
- Prevention is narrower than repair. For a release hold require a matching
  upstream breaking line for that unit and image, or a met condition for a
  lift. For missing monitoring require a fresh fleet observation and a probe
  that passed in the named container. Only that HealthCmd may be added. None
  of these observations is proof of a consumer outage.
- Unsupported targets and stale or conflicting evidence stay with Operations.
  Add independently reviewed observers before enabling new classes of repair.
  The native verdict records the decision in classify-check.json. A deferred
  self-proposal ends without another engineering retry; plan.json records
  the decision and the incident history remains open. No change to direct
  recovery, escalation, native updates, the factory upgrade or rollback.

## Operations and recovery

Use `assets/fault-intake.py history` in the live city for recorded problems.
Use `assets/scorecard.py` for current evidence. Routine records live under
`/srv/marble/state/attention/`. Treat them as private. A mail receipt means
accepted by the transport, not confirmed read or acted on by a human.

On the host, run the following non-delivering check with `pipefail` set:

```sh
podman exec marble python3 -B /srv/marble/city/assets/outcome-probe.py |
  python3 -B ~/.local/share/openclaw-host/current/host/marble-evaluate.py
```

The fixed cases exercise installed code without making a customer request.
They do not prove live delivery or provide tamper-proof execution. Keep
independent review. For rollback, revert only the offending commits in
isolated clones, fast-forward the state checkout, run `host/host-pin.sh`,
then apply the reverted Marble commit with `marble/city-apply.sh`. Check both
pins, city drift and the watchdog. Preserve pending urgent messages and
incident receipts. Do not replay routine history into the mailbox.
