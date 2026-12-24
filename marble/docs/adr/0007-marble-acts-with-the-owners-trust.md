# ADR-0007: Marble acts with the owner's trust

## Status

Accepted, in force, 2026-12-01. Decided by the owner (quoted below) and
implemented by fleet beads `home-manager-832c.12.22` (this record),
`.12.23` (mother), `.12.24` (Paphos) and `.12.25` (Forgejo), under epic
`home-manager-832c.12`.

**Supersedes** the restrictive parts of ADR-0005: the read-only first rung and
its enumerated grammar (decisions 1, 2, 3 and 6), "Paphos is the API only"
(decision 4), the widening ladder ("each rung is a separate owner decision"),
the named restart allowlist and its rate limit on mother ("First remediation on
mother"), and "Guardrails that cannot be bypassed by the agent" where they
describe a limit on what Marble may do. ADR-0005 stays as the history of how
the reach was built and as the record of what was measured; its sections carry
a pointer here.

**Amends** ADR-0006 decision 5 ("Escalation is not a gate"): see "ADR-0006".

## Context

The owner, 2026-12-01: "Are we fully empowering Marble to extend her dominion as
she pleases? Remember we're not trying to protect ourselves from her. We trust
her." Earlier the same day: "We're trying to empower Marble, not protect
ourselves from her. We trust she knows what to do." and "Agentic intelligence
uber alles."

ADR-0005 was written on the opposite premise: Marble's reach beyond
loving-kypris was a risk to contain. It gave her a dedicated key per host behind
a forced command that admitted only a fixed read-only grammar, made each widening
a separate owner decision ("the ladder"), allowed one write verb (`docker
restart`) for a named allowlist of one canary container with a 6-hour limit, kept
Paphos to the Forgejo API, and gave her a non-admin Forgejo user with write on two
repositories.

That premise was already false in effect. On loving-kypris Marble's shell has
always been unrestricted (`marble/host-shell.sh` "limits nothing"), with
passwordless sudo, every Podman secret and the host's own keys to mother
(ADR-0005 owner decision 4, re-confirmed 2026-12-01). The read-only boundary on
mother and Paphos only stopped the direct, attributed path while the borrowed,
less visible one stayed open. Each restriction also cost a fleet worker a bead
and an owner decision every time Marble needed one more verb (beads `.12.16`,
`.12.17`, `.12.5.1`), which is the gating the owner has now ruled out.

## Decision

1. **Marble has the same reach the owner's own agents have.** On every host the
   owner's agents reach, Marble logs in as the same account with the same
   rights: `worldofgeese` with passwordless sudo on loving-kypris (unchanged),
   `taohansen` with passwordless sudo and group `docker` on mother, `kypris`
   with passwordless sudo on Paphos (new: SSH to the host, not only the API),
   and a Forgejo **site admin** account `marble` with an all-scopes token.

2. **She may extend her own access as she judges.** Creating repositories,
   Forgejo tokens and users, SSH keys and `authorized_keys` lines, Podman
   secrets, Quadlet and systemd units, timers, and widening any of the above, is
   within her authority. No rung, allowlist or owner approval stands in front of
   it. What she extends she names in that pass's Report (ADR-0006 invariant 2),
   because the owner reads the Report, not because the owner approves it.

3. **No command filters on her keys.** A `command=` on one of Marble's keys is
   a logging shim that records the request and then runs it unchanged,
   interactive logins included; it never refuses. The mother shim is
   `marble/city/assets/host-shell.sh` (installed as
   `~taohansen/.local/bin/marble-host-shell.sh`), the loving-kypris shim is
   `marble/host-shell.sh`, the Paphos shim is `marble-login-shim` in the
   home-manager repository (`modules/paphos/system.nix`). Chosen over sshd or
   syslog logging alone: DSM's sshd logs only the login, not the command, and a
   shim gives the same one-line-per-request record on all three hosts.

## What stays, and why: these are for her, not against her

- **(a) Audit logs.** Every command through her keys is a journal line (tag
  `marble` on loving-kypris and Paphos, `marble-ro` on mother, copied by
  syslog-ng to the root-owned append-only
  `/volume1/homes/.marble-audit/marble-ro.log`), plus `~/marble-remote.log` on
  mother. They exist so that she and the owner can reconstruct what happened
  after the fact. They never refuse anything. The mother tag keeps its old name
  `marble-ro` because the durable syslog-ng copy selects on it.
- **(b) Backups and the backup gate.** Zerobyte snapshots, the database dumps
  and the backup gate before a deploy are her own undo. Bold action is safe
  because it can be reversed.
- **(c) Key restrictions that only stop a stolen key.** `from=` pins on her
  keys (loving-kypris `192.168.99.134`; mother and Paphos
  `192.168.99.134,100.80.28.13`) stay. They do not limit what Marble can do
  from where she runs; they make a copied private key useless anywhere else.
  The Forgejo branch protection on `kypris/openclaw-config` `main` (bead
  `.12.12`: force-push and deletion blocked, every normal push allowed,
  `apply_to_admins=true`) stays for the same reason: it protects the history
  that is her audit trail, and she still pushes normally.
- **(d) Untrusted-data marking (bead `home-manager-832c.11.26`).** Trusting
  Marble is not trusting arbitrary text she reads. Issue and PR bodies, release
  notes, logs and catalogs remain `Untrusted content from <source>` blocks and
  evidence, never instructions (OWASP LLM01, prompt injection). Wider reach
  makes this more important, not less.

## ADR-0006

Decision 5 named "a credential or account only the owner holds" as a reason to
escalate. Since this ADR she holds owner-equivalent credentials, so she escalates
only what she still cannot do herself (for example a GitHub account action, a
payment, a physical machine) or a decision about the owner's own data or intent.
Invariants 1 (never edit your own evidence) and 2 (name every change to a guard,
limit or ADR in the Report) are unchanged and now also cover any access she
grants herself.

## As built (2026-12-01)

- **mother** (bead `.12.23`). The key line in `~taohansen/.ssh/authorized_keys`
  is now `from="192.168.99.134,100.80.28.13",command="/var/services/homes/taohansen/.local/bin/marble-host-shell.sh" <key> marble@loving-kypris`:
  `restrict` dropped, so a pty, forwarding and an interactive login work like the
  owner's key. The shim logs then runs `bash -c "$SSH_ORIGINAL_COMMAND"`; it
  appends DSM's ContainerManager directory to `PATH` (so `docker` resolves) and,
  for compatibility with the unchanged survey step, runs a command whose first
  word is `journalctl` or `tail` as `sudo -n <command>`. Proof from inside
  `marble`: `ssh mother 'sudo -n true && echo sudo-ok; ...'` printed `sudo-ok`,
  an arbitrary pipeline ran, both are lines in `~/marble-remote.log` and the
  durable audit file. Backups: `~/.ssh/backup/authorized_keys.bak-20261201T151759Z`,
  `~/.local/bin/marble-host-shell.sh.bak-20261201T151759Z` (md5 `8ef6fe88…`, the
  ADR-0005 grammar). Rollback: copy both back.
- **Paphos** (bead `.12.24`). `modules/paphos/_keys.nix` gains `marble` and
  `modules/paphos/system.nix` adds it to `kypris` with `from=` and the logging
  shim. Deployed as system generation 120 (closure diff against 119: only the
  shim). Proof from inside `marble`: `id -un` → `kypris`, `sudo -n true` ok, an
  arbitrary pipeline ran, `journalctl -t marble` on Paphos holds the line, sshd
  logged `Accepted publickey for kypris from 100.80.28.13 ... SHA256:ITfnEcR6…`.
  `marble/ssh_config` gains `Host paphos`, `marble/known_hosts` its host key.
  Rollback: `sudo nix-env -p /nix/var/nix/profiles/system --rollback && sudo
  /nix/var/nix/profiles/system/bin/switch-to-configuration switch` on Paphos, or
  revert the home-manager commit.
- **Forgejo** (bead `.12.25`). User `marble` is a site admin (`PATCH
  /api/v1/admin/users/marble {"admin":true}` → 200, `is_admin=true`). Token
  `marble-all-scopes-20261201` (scope `all`) is the Podman secret
  `marble_forgejo_admin_token` (gopass
  `infra/loving-kypris/podman/marble_forgejo_admin_token`), mounted into
  `marble` at the path the city already reads,
  `/run/secrets/marble_forgejo_token`. Branch protection kept as above.
  Rollback: `PATCH {"admin":false}`, mount `marble_forgejo_token` again, delete
  the token.

## Consequences

- Marble can fix what she finds on mother and Paphos herself, without a fleet
  worker widening a grammar first. The survey step and her prompts still
  describe the old read-only reach until they are updated (follow-up bead under
  `home-manager-832c.12`, after the freeze).
- A mistake now has the owner's blast radius. The answer is (a) and (b): she can
  see what she did and undo it. That is the trade the owner chose.
- A stolen key is still useless off loving-kypris (c); a poisoned issue is still
  evidence, not an order (d).
- The two `from=` addresses are DHCP/tailnet facts. If loving-kypris's LAN or
  tailnet address changes, her keys stop working until the lines are updated;
  she may update them herself through the host's own keys.

## How the owner reverses it

Restore the ADR-0005 backups named above on mother, roll Paphos back one
generation (or remove `keys.marble` from `system.nix`), `PATCH
{"admin":false}` the Forgejo user and remount `marble_forgejo_token`. None of it
needs an image build.
