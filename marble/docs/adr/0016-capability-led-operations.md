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
