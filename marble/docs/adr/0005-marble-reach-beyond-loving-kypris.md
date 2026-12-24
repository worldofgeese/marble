# ADR-0005: How Marble may reach mother, Paphos and the tailnet

## Status

**Partly superseded on 2026-12-01 by [ADR-0007](0007-marble-acts-with-the-owners-trust.md)**
(owner: "We're not trying to protect ourselves from her. We trust her."):
the read-only rung ladder, the enumerated grammar, the fixed restart allowlist,
"Paphos via the Forgejo API only" and "the owner approves each rung" no longer
apply. Marble has the owner's reach on mother and Paphos and may extend it. What
stays from this ADR: the audit log (decision 7), `from=` pins (they only stop a
stolen key), dedicated revocable keys (decision 8) and the untrusted-content rule
(home-manager-832c.11.26). The rest is kept as history.

Accepted 2026-11-30. Approved by the owner on 2026-11-30 (decisions 1, 3 and 4
below, bead `home-manager-832c.12.1`) and shipped in `b2ea74e` (the mother
wrapper and key). Decision 4 was re-confirmed on 2026-12-01 with the verified
root chain recorded as an accepted risk (bead `home-manager-832c.12.8`), and
Marble's loving-kypris key was pinned with `from=` the same day (bead
`home-manager-832c.12.9`). Decision 2 is still open. Decision 6 has a
planned first class on mother (2026-12-01, bead `home-manager-832c.12.5`):
see "First remediation on mother (planned 2026-12-01)". Its wrapper half
(`docker restart` for the allowlist `[marble-canary]`) was installed on
mother on 2026-12-01 under the owner's delegation (bead
`home-manager-832c.12.5.1`); the city remediation step is not built yet.

Status history: drafted 2026-11-30 as Proposed (awaiting owner approval) for
bead `home-manager-832c.12.1`; Accepted 2026-11-30; this header corrected
2026-12-01 (bead `home-manager-832c.12.7`).

## Context

The maintenance pass needs to see more than the host it runs on. Today its reach
is bounded by what one borrowed shell can do.

**Marble's own credentials.** The city reads its secrets from files in
`/run/secrets/`: `FORGEJO_TOKEN = "/run/secrets/factory_forgejo_token"`
(since 2026-12-01 `marble_forgejo_token`, Forgejo user `marble`; see decision 2 below) and
`GITHUB_TOKEN = "/run/secrets/factory_github_token"`
(`marble/city/assets/steps/_common.py:21-23`), and every Forgejo call goes to
`FORGEJO_API = "https://paphos.hound-celsius.ts.net/api/v1"` for `REPO =
"kypris/openclaw-config"` (`:18-20`). One SSH credential exists, pinned in
`/etc/ssh/ssh_config.d/50-marble.conf`: `IdentityFile
/run/secrets/factory_ssh_key`, `StrictHostKeyChecking yes`, and the only host it
may name is `loving-kypris`, reached at `host.containers.internal`. The
container has no `~/.ssh` and no `tailscale` binary (verified 2026-11-30: `ls
/home/marble/.ssh` reports "No such file or directory"; `command -v tailscale`
returns nothing). So the summary "Marble's reach ends at loving-kypris" (SPEC.md
problem #10) is true of Marble's *own* keys.

**It is not true in effect.** The host entry that authorises that key on
loving-kypris carried no `from=` (pinned since 2026-12-01, see "Marble's
loving-kypris key pin") and forces `marble/host-shell.sh`, whose own
header says it "limits nothing": it logs `ssh: $cmd` to the journal and runs
`bash -c "$cmd"` as `worldofgeese`. The host then holds its own credentials —
`~/.ssh/id_ed25519` with a `Host mother` stanza on port 2235, the Forgejo key
that the plan's Notes record as giving `kypris` root on Paphos, and passwordless
sudo (recorded there, not re-verified here; verified 2026-12-01, see "Owner
decisions recorded (2026-12-01)"). Composing those two facts is enough
to reach further than the SPEC assumes: run from the container on 2026-11-30,
`ssh loving-kypris "ssh mother hostname"` printed `mother`. Read-only, but it is
the widening bead 832c.12 exists to decide, happening already, unattributed and
unrecorded. Any design that only adds a new key would leave that path open and
unmentioned, which is why the borrowed path is the first thing this ADR asks the
owner to acknowledge.

**What the fleet already does for host reach, and what it therefore cannot
reuse.** `marble/host-shell.sh` is a *logging* wrapper, not a restriction, and
the city needs it that way: steps write pass folders, the git clone and quadlet
files on the host. loving-kypris is read-write by design; a read-only shell
there would break `survey.py` and every step that calls `host()`
(`_common.py:72`). The read-only question therefore applies to *other* hosts,
not to the host Marble runs on.

**mother.** Synology DSM: `uname -sr` reports `Linux 4.4.302+`, there is no
`docker` on `PATH` (the binary is
`/var/packages/ContainerManager/target/usr/bin/docker`), `/usr/bin/systemctl`
exists, `systemctl --user list-units` fails with "Failed to get D-Bus
connection: Connection refused", and `/usr/bin/journalctl` exists (verified
2026-11-30). `~/.ssh/authorized_keys` on mother already admits loving-kypris's
key with `from="192.168.99.134,100.80.28.13"`, which is the precedent this ADR
follows. The bead and the "other hosts" section of `AGENTS.md` record that
MagicDNS to mother was rejected and only the LAN worked; that is now stale.
Verified 2026-11-30: `ssh mother` from loving-kypris reports
`SSH_CLIENT=100.80.28.13`, and the LAN address reports `192.168.99.134`. Both
paths work, so `from=` cannot rely on one of them being dead.

**Paphos.** "Paphos" means two different things and only one is in scope now:
the Forgejo service at `paphos.hound-celsius.ts.net/api/v1`, which Marble
already reads and writes through the API, and the host itself, where Paphos is
reached today only by borrowing the Forgejo key from loving-kypris. The API path
is already exercised: read checks against `/api/v1/user`,
`/repos/kypris/openclaw-config/issues` and `/pulls` all return 200 with the
factory token (verified 2026-11-30, token never printed). The bead records that
token's scopes as `write:issue, write:repository, read:user`; the scopes were
not introspected from the token, so treat the list as recorded, not verified.

**The tailnet.** Marble has no tailnet identity. It arrives at loving-kypris as
`host.containers.internal`, and loving-kypris is an ordinary user device
(`100.80.28.13`) under `worldofgeese@`; the tagged identities (`tagged-devices`)
are `docktail-host`, `instinct-e2b` and `oracle`, none of them Marble. A tailnet
ACL therefore cannot tell Marble apart from the host today.

**Why a decision is needed rather than a change.** SPEC.md decision #8 lets
Marble "widen its other limits, including the credentials it can reach, but it
reports each widening", while the plan keeps mother and Paphos out of scope (#4,
#27). Widening reach needs the owner to override that scope; it is not something
the autonomy boundary already permits. The owner also fixed the shape of any
guard: "Guards should be implemented using native Gas City primitives not random
shit we throw on top of it to restrict it."

## Decision

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: decisions 1, 2, 3, 4 and 6 (read-only first, the enumerated grammar, the filtering wrapper, Paphos API-only, remediation as a separate approval). Decisions 5, 7 and 8 stand.

1. **Read-only first, on a dedicated credential per host.** Each newly reachable
   host gets its own key, used by Marble and nothing else, whose
   `authorized_keys` entry carries both `from="<loving-kypris LAN
   address>,100.80.28.13"` and `command="/path/to/read-shell.sh"`. Dedicated
   because it is revocable by deleting one line and attributable in a journal;
   pinned by `from=` because a stolen key is useless off those two addresses.
   Rejected: reusing the host's keys (`id_ed25519`, the Forgejo key). They are
   not Marble's, deleting them breaks the fleet, and their use is
   indistinguishable from the owner's own.

2. **Read-only means an enumerated verb set per host, not a claim.** On mother
   the shipped grammar is `df`, `free`, `uptime`, `uname`,
   `systemctl is-active <unit>`, `journalctl -u <unit> -n <1-500> --no-pager`,
   `podman ps [-a|--all|--no-trunc]` and `cat` on a bounded
   `/etc/os-release`-class list. Not `systemctl --user` (DSM cannot connect),
   not Quadlet (DSM has none), not `docker ps` (the binary is off `PATH` and is
   not enumerated), not `restart|stop|rm`, not `compose up`. (Widened on
   2026-12-01 at rung 2: `podman ps` replaced by `docker ps`/`docker logs`, and
   `tail` of fixed `/var/log` files added; see "Rung 2 on mother (2026-12-01)".) Remediation verbs
   are deferred to decision 6. A read-only credential that can also restart a
   unit is not a read-only credential, and the boundary must be checkable by
   reading the allowlist rather than by trusting a prompt.

3. **`marble/city/assets/host-shell.sh` is the wrapper, shaped like the
   loving-kypris `host-shell.sh`.** It reads `SSH_ORIGINAL_COMMAND`, tokenises
   without a shell, matches the argv against the allowlist, and logs exactly
   one line `<UTC timestamp> <remote user> <command>` (with
   `(refused: <reason>)` on refusal) to the host journal under tag `marble-ro`
   and to `~/marble-remote.log`, before it either `exec`s the argv or exits
   **96**. CR, LF and backslash are escaped, so a request cannot forge a line. It is a
   credential boundary enforced by OpenSSH `command=`, not a veto inside a step,
   which is why it does not contradict the owner's "native primitives" rule: the
   city's own guards stay in `[orders]` and `[steps.check]`, and what this
   wrapper constrains is the key, the way `from=` does.

4. **Paphos, phase one, is the API only.** A second Forgejo token scoped
   `read:issue`, `read:repository`, `read:user` serves the survey lane;
   the write token (`factory_forgejo_token`, since 2026-12-01
   `marble_forgejo_token`) keeps its write scopes for the request, plan, deploy
   and report lanes (`marble/city/assets/steps/request.py`, `deploy.py:535`
   pushes to `main` with Marble's trailer). Two tokens rather than one re-scoped
   token, because narrowing the existing token would break the pass. No SSH to
   the Paphos host in phase one: it buys little the API does not already answer,
   and it is the key that gives root.

5. **No tailnet identity for Marble, this phase.** Tailnet ACLs cannot single
   out an agent that shares the host's device identity, and giving Marble its
   own tagged identity means a sidecar with its own Tailscale node, state and
   login server — a separate decision with its own failure modes. Until then the
   controls are `from=` on the far host and the wrapper, and tailnet ACLs only
   constrain loving-kypris as a whole. Rejected: tagging loving-kypris
   `tag:marble-egress`. It would confine the host's own admin traffic along with
   Marble's, and it would still not distinguish the two.

6. **Remediation verbs are a later, separately approved change.** Restarting a
   unit, pruning a volume or rotating a credential needs its own ADR decision
   and the same three guards: dedicated key, `from=`, logging wrapper with an
   allowlist that has been widened deliberately. Proposing them now would
   smuggle write access inside a read-only decision.

7. **The Report proves the boundary.** Each survey step writes `marble.reach`
   metadata: host, commands run, exit statuses, refusals. `report.py` prints a
   Reach section from that metadata and links the journal query (`journalctl -t
   marble-ro -g "^"`), so the proof is the host's journal, not Marble's own
   summary. (As built, mother's wrapper writes both:
   `logger -t marble-ro` reaches DSM's journal, which only root and group
   `log` read, so the owner queries it with `sudo`, and `~/marble-remote.log`.
   See "Provisioned implementation".) A pass that reaches nothing says so; a pass that is refused says
   that too. This is deliberately the same shape as the rest of the Report, and
   it is what makes "read-only" checkable after the fact.

8. **Revocation is deleting a line.** Remove the host's `authorized_keys` entry
   and the key is dead everywhere: no code change, no city edit, no rebuild. For
   the API lane, revoke the read-scoped token in Forgejo. For the tailnet, there
   is nothing to revoke because decision 5 grants nothing. Reversal is
   deliberately not a code path: a revocation that needs a deploy can fail at
   the moment it is needed.

## Consequences

- Reach becomes deliberate, attributed and reversible: every command on another
  host is a journal line under `marble-ro`, and every credential is one line
  away from being dead.
- The borrowed path through loving-kypris's own keys is *not* closed by this
  ADR, and cannot be without changing how the pass works on its own host. Until
  the owner decides otherwise, the honest statement is that Marble's effective
  reach is the host's, not its own; the read-only keys make the deliberate part
  visible, not the whole path.
- Two tokens for one Forgejo account mean two things to rotate, and a survey
  that silently keeps using the write token would defeat the point. The scope of
  each is only as good as which `IdentityFile`/secret a step names, so a step
  that reaches for the write token is a code change in review, not a prompt
  choice.
- `from=` now accepts two addresses because both work; if the tailnet address
  changes, the key stops admitting Marble and the survey fails closed rather
  than silently using something else.
- mother's DSM is a fixed, old target (`Linux 4.4.302+`): no Quadlet, no
  `systemctl --user`, and a `docker` binary off `PATH`. Any future widening has
  to be written against that reality, not against the Quadlet model used on
  loving-kypris.
- Phase one can diagnose but not fix. A survey that finds a stopped unit on
  mother produces a request and a Report line, and a person acts; that gap is
  the cost of the boundary and the reason decision 6 exists.
- Because the maintainer keeps the host's reach (owner decision 4), text written
  outside the factory must not steer it. Release notes, logs, model catalogs and
  issue text are evidence, not instructions: a rule in
  `marble/city/agents/maintainer/prompt.template.md` says so, the steps put such
  text in blocks labelled `Untrusted content from <source>`
  (`_common.untrusted_block`), and `marble/city/tests/test_prompt_untrusted.py`
  pins both (home-manager-832c.11.26, OWASP LLM01). It is a prompt rule, not a
  filter: the model still reads everything.
- Irreversible in one respect only: once a host's `authorized_keys` names a
  `marble` key, the journal holds a record of every command it ran. That record
  is a feature, but it means commands Marble runs are attributable to Marble
  forever, including the ones a later design would rather forget.

## Guardrails that cannot be bypassed by the agent

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: guardrails that limit what Marble may do (the allowlist in the credential, "Marble cannot install its own key") are withdrawn; `from=` and logging stay.

- **The allowlist is in the credential.** The verb set lives in the `command=`
  entry on the far host, outside the container, in a file Marble cannot write.
  Changing it is an owner/admin act on that host, not a city change.
- **`from=` is checked by sshd**, before any command runs and before the wrapper
  is invoked. A key copied out of the container is inert.
- **The wrapper logs before it decides**, so a refusal and a success are both
  evidence; a run that logs nothing did not go through the credential.
- **Marble cannot install its own key on mother or Paphos** without first
  writing `authorized_keys` as `taohansen`/`kypris`, which is a write to another
  host's credential store and outside the allowlist. It could do so today
  through the unrestricted host shell; that path is the one this ADR records
  rather than pretends away; the owner chose to keep it open (decision 4,
  re-confirmed 2026-12-01).
- **The Report cannot overstate reach**: `marble.reach` is written from what the
  step actually ran, and `report.py` prints it beside the journal link, so a
  pass that claims to have surveyed mother without a journal line is visibly
  wrong.

## How the owner reverses it

- Revoke a host: delete that host's `authorized_keys` line. Marble's next survey
  fails closed and the pass reports a failed reach, not a silent skip.
- Revoke the API lane: revoke the read-scoped token in Forgejo and remove the
  step that names it.
- Revoke everything at once: delete every `marble` key entry and the read token;
  Marble returns to the reach it has today, with no city change and no rebuild.
- Nothing in this ADR creates state that outlives its credentials: there is no
  agent on the far host, no cron, no listener, and no tailnet node.

## Owner decisions recorded (2026-11-30)

1. Read-only reach only — one dedicated `from=`-pinned key per host behind a
   logging forced command, remediation deferred — **approved** ("12.1 A").
2. A second, read-scoped Forgejo token for the survey lane — **not decided**;
   the write-scoped token remains the only Forgejo token, so the survey lane
   still carries write scopes. Since 2026-12-01 (owner: "Sure you can give
   Marble her own", bead home-manager-832c.12.10) that token belongs to the
   Forgejo user `marble` (not an admin, write on `kypris/openclaw-config` and
   `kypris/marble-jsonl-archive` only), mounted as `marble_forgejo_token`; the
   site-admin `kypris` token `factory_forgejo_token` no longer mounts into the
   factory.
3. No tailnet identity for Marble this phase — **approved** ("no Tailscale
   client inside the factory").
4. The read-only boundary applies to mother and Paphos but not to
   loving-kypris, and the borrowed path through the host's own keys stays open —
   **approved**.

## Owner decisions recorded (2026-12-01)

4. **Re-confirmed, option (a): keep passwordless sudo on loving-kypris and the
   borrowed path, as an accepted risk** (bead `home-manager-832c.12.8`; owner's
   stance: "We're trying to empower Marble, not protect ourselves from her").
   Decision 4 was first approved before the chain below was verified. Verified
   2026-12-01:
   - The maintainer model has a Bash tool, and `marble/host-shell.sh` runs
     `exec bash -c "$cmd"` as `worldofgeese`: it logs and limits nothing.
   - `sudo -n true` as `worldofgeese` on loving-kypris succeeds: passwordless
     sudo, so root on the host.
   - Root (and `worldofgeese` itself) reaches all 80 rootless Podman secrets,
     every volume and `~/.ssh/id_ed25519`.
   - That key's line on mother carries only `from="192.168.99.134,100.80.28.13"`
     (no `command=`): an unrestricted shell as `taohansen`, whose groups are
     `users`, `administrators` and `docker` (`docker` is root-equivalent).
   - Third-party text (release notes) reaches the same model, and ADR-0003
     sends its context to providers that may log or train on it.
   - Signal: 14 days of host journal tag `marble` showed 0 hits for sudo,
     secret reads or `ssh mother`; no observed misuse.

   Accepted because Marble's reach on its own host is the point of the
   factory. The controls kept are attribution (every command is a `marble`
   journal line) and closing paths that only an outsider would use: the
   `from=` pin below. Not chosen: (b) dropping passwordless sudo.

5. **Pin Marble's loving-kypris key to where Marble connects from** (bead
   `home-manager-832c.12.9`). See the next section.

## Marble's loving-kypris key pin (2026-12-01)

The line in `~/.ssh/authorized_keys.d/marble` on loving-kypris is hand-installed
(nothing in this repository writes it; sshd reads
`.ssh/authorized_keys .ssh/authorized_keys.d/*`). It is now:

`from="192.168.99.134",command="/var/home/worldofgeese/.local/share/openclaw-host/current/host/host-shell.sh",no-agent-forwarding,no-X11-forwarding,no-port-forwarding,no-pty <key> marble@loving-kypris`

- **Why `192.168.99.134` and not a Podman subnet.** `marble` is on
  `openclaw_default` (`10.89.0.0/24`, container `10.89.0.28`), but rootless
  Podman uses pasta: `host.containers.internal` is `169.254.1.2` in the
  container, and pasta opens the host-side connection itself. Measured with
  `podman exec marble ssh host ...`: `ss -tn` showed
  `192.168.99.134:22 <- 192.168.99.134:50712`, sshd logged
  `Accepted publickey for worldofgeese from 192.168.99.134`, and
  `SSH_CONNECTION=192.168.99.134 50726 192.168.99.134 22`. A `10.88/10.89` pin
  would have locked Marble out.
- **What it closes.** The key now works only from that address, so a copy of
  `/run/secrets/factory_ssh_key` is refused from the LAN, the tailnet and
  loopback. `no-pty` is safe: every caller (`assets/steps/_common.py` `host()`,
  `assets/checks/health.py`, `assets/steps/factory-build.py`) runs
  `ssh host <script>` from `subprocess` without a terminal, and the host journal
  had 0 `ssh: interactive shell` lines out of 1495 `ssh:` lines in 14 days. An
  empty command still gets `bash -l`, without a pty. No caller forwards ports,
  agents or X11.
- **Proof, 2026-12-01.** From inside `marble`: `ssh host true` exited 0;
  `_common.host("true")`, `health.py`'s probe, `unit_verdict`,
  `container_verdict` and `command_verdict` for `marble.service` all passed; a
  200000-byte stdin stream (the `factory-build.py` pattern) came back intact.
  Refusal, from one-shot containers on loving-kypris mounting the
  `factory_ssh_key` secret (the key was never copied): `--network host` to
  `127.0.0.1` and to `100.80.28.13`, and `--network slirp4netns` to `10.0.2.2`,
  each exited 255 with `Permission denied (publickey,...)`, and sshd logged
  `Authentication tried for worldofgeese with correct key but not from a
  permitted host (host=127.0.0.1, ip=127.0.0.1, required=192.168.99.134)` and
  `Refused by key options` (likewise for `100.80.28.13`).
- **Dependency.** `eno1` gets `192.168.99.134` from DHCP (`ipv4.method auto`),
  the same address mother's `from=` lines already depend on. If it changes,
  Marble's host shell is refused until the line is updated; the host journal
  says so (`required=192.168.99.134`).
- **Reversal.** The previous line is in
  `~/.ssh/backup/marble.bak-20261201T041423Z`. Backups must not stay in
  `authorized_keys.d/`: sshd reads every file there.
- firewalld zone `FedoraServer` (eno1), each flag queried on its own:
  `--list-services` → `dhcpv6-client ssh`; `--list-ports` →
  `3021/tcp 8090/tcp 8788/tcp 9696/tcp 30000/tcp 41641/udp`.

## Provisioned implementation (2026-11-30)

The read-only decision is live, not a plan:

- **Key.** `ssh-keygen -t ed25519 -N '' -C marble@loving-kypris` was run inside
  the `marble` container, as the marble user, writing
  `/srv/marble/state/ssh/id_ed25519` (private, mode 0600, directory 0700) on the
  `openclaw_marble_work` volume. That volume is already mounted at `/srv/marble`,
  which is why the key is a file there and not a `Secret=`: Podman cannot attach
  a new secret mount to a running container, and the owner asked for reach now,
  not after a factory rebuild. The path is named in `marble/ssh_config` under
  `Host mother`, so the next image build uses the same file; the quadlet comment
  above `Volume=openclaw_marble_work` records why it is not a secret. The private
  key was never printed, never in argv, and is not in the repository.
- **Known host.** `marble/known_hosts` gained
  `[mother.hound-celsius.ts.net]:2235 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3RJmlwFcHFbnf3CR0z87tJryhhNXlC3SQLRiCayrDz`,
  the key `ssh-keygen -F` already found in loving-kypris's own known_hosts.
  `StrictHostKeyChecking yes` therefore still holds, and an unexpected host key
  fails closed.
- **Wrapper.** `marble/city/assets/host-shell.sh` is installed on mother as
  `~taohansen/.local/bin/marble-host-shell.sh`. It refuses an empty command
  (interactive shell) and any command containing `; & | > < $ \`` or a newline
  with 96, then allows exactly:
  - `df [-h|-k|-P|-T|-i] [<absolute path>]`
  - `free [-b|-k|-m|-g|-h|-t]`
  - `uptime`
  - `uname [-a|-s|-r|-m|-n|-srm|-rs|-rsm]`
  - `systemctl is-active <unit>`
  - `journalctl -u <unit> -n <1-500> --no-pager` (any flag order)
  - `podman ps [-a|--all|--no-trunc]`
  - `cat` of `/etc/os-release`, `/usr/lib/os-release`, `/etc/hostname`,
    `/etc/hosts`, `/etc/VERSION`, `/etc.defaults/VERSION`, `/proc/loadavg`,
    `/proc/meminfo`, `/proc/uptime`, `/proc/cpuinfo`, `/proc/version`
  Unit names match `[A-Za-z0-9@._:-]+`, so `--user` and paths are not units.
  The argv is executed directly, never through a shell.
- **credential line.** Mother's `~taohansen/.ssh/authorized_keys` gained exactly
  one line:
  `from="192.168.99.134,100.80.28.13",command="~taohansen/.local/bin/marble-host-shell.sh",no-port-forwarding,no-agent-forwarding,no-pty <marble-ed25519-public-key> marble@loving-kypris`.
  As of 2026-12-01 the live line is
  `restrict,from="192.168.99.134,100.80.28.13",command="/var/services/homes/taohansen/.local/bin/marble-host-shell.sh" <key> marble@loving-kypris`:
  an absolute path, not `~taohansen/...`, and `restrict` in place of the three
  `no-*` options.
  The file was copied to a timestamped backup first, and a diff against that
  backup shows only the added line. `restrict` (OpenSSH 8.2p1 on mother) turns
  off port, agent and X11 forwarding, the pty and `~/.ssh/rc` in one word; it
  replaced the original explicit `no-port-forwarding,no-agent-forwarding,no-pty`
  (bead `home-manager-832c.12.13`).
- **Log.** One line per request, `<UTC timestamp> <remote user> <command>`
  with `(refused: <reason>)` on refusal, written after the decision and before
  the exec (bead `home-manager-832c.12.12`). It goes to mother's journal via
  `logger -t marble-ro -p auth.info` (root-owned, readable with
  `sudo journalctl -t marble-ro --no-pager`; DSM journald is
  `Storage=volatile` with an 8 MiB runtime journal and `ForwardToSyslog=no`,
  so on 2026-12-01 an entry lasted only about an hour; since then syslog-ng
  copies every `marble-ro` entry to the root-owned, append-only
  `/volume1/homes/.marble-audit/marble-ro.log`, rule
  `marble/mother/marble-ro.syslog-ng.conf`, bead `home-manager-832c.12.12.1`) and to `marble-remote.log` two directories above the script, i.e.
  `~/marble-remote.log`. The path comes from where the script is installed,
  never from the environment, and CR, LF and backslash are escaped so a
  request cannot forge a line. Marble's key reaches neither: it can only run
  the grammar.
- **Tests.** `marble/city/tests/test_host_shell.py` runs the wrapper with a fake
  `SSH_ORIGINAL_COMMAND` and stub programs, pinning the allowed verbs, the
  refusals and the log line without a key or a network.
- **Survey (bead `home-manager-832c.12.3`).** The survey step runs
  `marble/city/assets/steps/mother.py`: 15 grammar commands (`/etc/VERSION`,
  `/proc` reads, `df -P -k` of `/` and `/volume1`, `systemctl is-active` and
  `journalctl -u` of four units), at most 45 s, stopping at the first exit 255.
  It writes `survey/mother.json` and `marble.reach` (each command and its exit
  status); health conditions become `Finding on mother: ...` issues and readable
  journal lines become log patterns, both under `log-pattern`. The Report prints
  a mother section. Measured 2026-12-01: `podman ps` exits 127 (no podman on
  DSM) and `journalctl` prints `No journal files were found` for `taohansen`, so
  containers and unit logs were not visible (beads `home-manager-832c.12.16`,
  `home-manager-832c.12.17`); fixed at ladder rung 2 the same day, see "Rung 2
  on mother (2026-12-01)".

## Rung 2 on mother (2026-12-01)

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: the mother grammar is replaced by a logging-only shim; the measurements here (DSM paths, sudo, docker) still hold.

Beads `home-manager-832c.12.16` and `home-manager-832c.12.17`, decided by a fleet
worker under the owner's standing delegation ("full autonomy: decide within
ADRs") and recorded on both beads. Measured on mother first: `podman` is not
installed; `docker` 24.0.2 is
`/var/packages/ContainerManager/target/usr/bin/docker`, off sshd's
`PATH=/usr/bin:/bin:/usr/sbin:/sbin`, and works for `taohansen` (group
`docker`); journald is root/group `log` only and `/var/log/messages`,
`kern.log` etc. are `0660 system:log`; `taohansen` is not in `log` but has
`(ALL) NOPASSWD: ALL`.

- **Containers.** `podman ps` is gone (it could only exit 127). The grammar adds
  `docker ps [-a|--all] [--no-trunc] [--format json]` and
  `docker logs --tail <1-500> [-t|--timestamps] <name>` (name
  `[A-Za-z0-9][A-Za-z0-9_.-]*`, at most 128 characters; no `-f`, no `--since`).
  The wrapper runs the absolute binary when it exists. No `inspect` (it prints
  containers' environment, which holds secrets), no `exec`, `restart`, `stop`,
  `rm`, `compose`, and no Go templates in `--format`.
- **Logs.** `journalctl -u <unit> -n <1-500> --no-pager` keeps its grammar but
  the wrapper now runs it as `sudo -n /usr/bin/journalctl <checked argv>`, and a
  new `tail -n <1-500> <file>` runs as `sudo -n /usr/bin/tail` for exactly
  `/var/log/{messages,kern.log,disk.log,datascrubbing.log,partition.log,iscsi.log}`
  (`auth.log` is left out). Chosen over adding `taohansen` to group `log`:
  DSM manages its group file, and a group change would widen every login of
  `taohansen`, not just this key. It is not a widening of effective privilege:
  `taohansen` is already root-equivalent through `docker` and `sudo`; what the
  key can reach is still only the argv the wrapper has checked, and neither
  binary writes (`--no-pager` stops journalctl from starting a pager).
- **Survey.** `marble/city/assets/steps/mother.py` lists containers with
  `docker ps -a --format json`; one not running or reporting `(unhealthy)` is a
  `Finding on mother: ...`. Journal lines now flow into log patterns with no
  further change.
- **Installed.** The previous wrapper is kept beside it as
  `~taohansen/.local/bin/marble-host-shell.sh.bak-<UTC timestamp>`; reversal is
  copying it back.

## First remediation on mother (planned 2026-12-01)

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: the named restart allowlist, the in-credential precondition and the 6-hour limit are gone; Marble may restart, stop or fix any container on mother as she judges.

Bead `home-manager-832c.12.5`, decided by a fleet worker under the owner's
standing delegation and recorded on the bead. It is the plan for ladder rung 3
and decision 6 on mother. The ladder makes rung 3 an owner decision; the
owner delegated it on 2026-12-01 ("All decisions waiting on me are common
sense calls by you"), recorded on the tracer bead (`home-manager-832c.12.5.1`).
Installed 2026-12-01: the wrapper verb, its guards and the `marble-canary`
container. Not yet built: the city remediation step, its metadata and Report
line (change freeze on `assets/steps/*`; follow-up bead under the tracer).

**What the evidence offered.** The read-only survey (beads `.12.3`, `.12.16`)
sees 13 containers. On 2026-12-01 at 10:34 UTC all were running and 4 had
health checks (`transmission`, `gluetun`, `jellyfin`, `dockhand`). The one open
finding is sustained load, about 2× the 2 CPUs (bead `.12.18`, Forgejo #671).
That finding has no known cause, and fixing load would mean stopping a
workload, which is a judgement call and not a repair. So the first class is
the smallest repair that has a mechanical trigger and a mechanical proof.

**Decision: restart one allowlisted, broken container.**

- **Verb.** The wrapper gains exactly one write form:
  `docker restart <name>`, run as the absolute ContainerManager binary. No
  `-t`/`--time`, no second name, no `start`, `stop`, `kill`, `rm`, `pull`,
  `compose`, `exec` and no `update`. Image updates stay out of scope.
- **Named allowlist in the wrapper.** The wrapper on mother holds the list of
  names, so Marble cannot edit it. A pattern is not allowed (rung 3). The first
  list is `marble-canary` only: a busybox container made for the tracer, whose
  health check is `test -f /tmp/ok` and whose command creates `/tmp/ok` on
  start. Real containers go on the list only after the tracer is proved, as a
  separate recorded decision. Candidates: `openspeedtest`, `dockhand`, `seerr`,
  `bazarr`, `sonarr`, `radarr`, `nzbget`, `jellyfin`. These stay off the list:
  - `gluetun` and `transmission`: transmission is believed to use gluetun's
    network namespace. Restarting one alone can strand the other, and the
    read-only grammar cannot confirm this because `inspect` is excluded.
  - `tang`: other hosts depend on it to unlock their disks at boot.
  - `cloudflared`: it is the only ingress path.
  - `tdarr`: a restart loses long transcodes, and it is the suspect in
    `.12.18`.
- **Precondition in the credential.** Before it restarts a container, the
  wrapper reads that container's state itself from `docker ps -a`, matching
  the name exactly. It allows the restart only in two
  cases: the status is `(unhealthy)`, or the container has exited with a code
  other than 0, 137 or 143. Those three codes mean a person stopped it, and
  Marble must not undo an owner's deliberate stop. A healthy, starting or
  deliberately stopped container is refused with exit 96 (`refused: not
  broken`).
- **Rate limit in the credential.** If `~/marble-remote.log` (written only by
  the wrapper) has an allowed `docker restart <name>` in the last 6 hours, the
  wrapper refuses that name with exit 96 (`refused: restarted within 6h`). A
  crash loop gets one restart, and then a person.
- **Trigger in the city.** The mother survey step turns a broken container
  into a `Finding on mother: ...`. A remediation step then asks for at most one
  restart per container per pass, and only for allowlisted names. The step does
  not hold the guard; the wrapper does. The step is the caller.

**Logging.** The wrapper logs each restart like any other request: before the
`exec`, one line in the `marble-ro` journal, the append-only
`/volume1/homes/.marble-audit/marble-ro.log` and `~/marble-remote.log`. A
refusal logs its reason. The pass writes `marble.remediation` metadata with
host, name, state before, the restart's exit status, state after and the
verdict. The Report prints a "Remediation on mother" line for each restart:
restarted and healthy, restarted and still broken, or refused with the reason.

**Check and undo.** After the restart, the step polls
`docker ps -a --format json` for up to 180 s, a settle window rather than an
immediate check (SPEC story 9). The container must be running, and if it has
a health check, `(healthy)`. A restart creates no state to revert, because
the container returns to the state the survey expected. So "undo" here means
two things:

- When the check fails, there is no second restart (the wrapper's 6-hour
  limit enforces this). The step opens or updates a Forgejo issue
  `Remediation failed on mother: <name>`, the Report says restarted and still
  broken, and a person acts.
- To withdraw the capability, copy the previous wrapper back from
  `~taohansen/.local/bin/marble-host-shell.sh.bak-<UTC timestamp>`, which is
  saved before the install. To withdraw everything, delete the
  `authorized_keys` line, as in decision 8. Neither needs a deploy.

**Evidence that closes the tracer.**

1. Tests that fail on the code before the change:
   - In `test_host_shell.py`, an allowlisted broken name is restarted. A
     healthy name, a deliberately stopped name (exit 0, 137 or 143), a name
     not on the list, a second restart within 6 hours, extra arguments and
     the other write verbs all return 96, and each writes one log line.
   - The mother step tests cover trigger, settle, verdict and the Report line.
2. Live refusals through Marble's key: restarting the healthy
   `marble-canary`, restarting `gluetun`, and `docker stop marble-canary` each
   return 96 and are logged.
3. Live repair. A fleet worker breaks the canary by removing `/tmp/ok` over
   the owner's path, not Marble's key. The next pass's Report shows
   `marble-canary` restarted and healthy. The audit file holds the line, and
   `docker ps` shows the canary `Up` and `(healthy)` with its pass id.
4. One wrapper md5 matches between the repository and mother, and the backup
   is named on the bead.

## The widening ladder

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: there is no ladder. Marble extends her own reach and names it in the Report (ADR-0006 invariant 2).

Each rung is a separate owner decision; none is implied by the one below it.

1. **Read-only (now).** The grammar above, exit 96 otherwise. A refusal is a
   Report line, not a retry.
2. **Read-only, wider.** Another read verb (`docker ps`, a longer journal
   window) is added to the wrapper by an owner edit on mother plus a matching
   test in `test_host_shell.py`. Same key, same `from=`, same log.
3. **Write with the same guards.** Only `systemctl restart|stop <unit>` and
   `podman`-equivalent actions would be added, still through this wrapper, still
   logged, still pinned by `from=`, and now requiring a named unit allowlist
   rather than a pattern (planned first class on mother: "First remediation
   on mother (planned 2026-12-01)"). This needs its own ADR decision (decision 6) because
   a wrapper that can restart is no longer read-only, and the Report must say
   which pass restarted what.
4. **Broad host access.** Would mean abandoning the wrapper contract (a shell,
   or multiple verbs composed), and therefore a fresh ADR. This ADR's
   guardrails do not cover it.

Nothing on the ladder grants Paphos host access; that stays Forgejo-API-only,
and a future Paphos rung would be a different decision with a different key.

## How a future host is added

> **Superseded by [ADR-0007](0007-marble-acts-with-the-owners-trust.md) (2026-12-01)**: Marble may add a host herself. Steps 2, 4 (with a logging-only `command=`), 5 and 7 remain good practice; step 1 (owner approval) and the read-only grammar do not apply.

1. Owner approves the host and its read-only grammar (an ADR decision, not a
   code change).
2. Generate a new ed25519 key for Marble, per host, on the work volume:
   `podman exec marble ssh-keygen -t ed25519 -N '' -C marble@loving-kypris \
   -f /srv/marble/state/ssh/<host>_ed25519`, then `chmod 600`.
3. Install the wrapper (a host-specific copy, or this one if the grammar fits)
   under the remote user's home, mode 0755.
4. Append one `authorized_keys` line on that host after a timestamped backup:
   `restrict,from="<loving-kypris LAN>,<loving-kypris tailnet>",command="<wrapper>" <public key> marble@loving-kypris`.
   Diff the file to prove only the addition.
5. Add `Host <name>` to `marble/ssh_config` with `IdentityFile` naming that key,
   `StrictHostKeyChecking yes`, and the host key to `marble/known_hosts`.
   Both files are bind-mounted from the checkout into the container
   (`openclaw.quadlets`, bead `home-manager-832c.12.15`), so deploying the
   change restarts `marble` with them; no image build is needed.
6. Prove from inside the container: an allowed command exits 0, a refused one
   exits 96 and writes a log line, and a write verb exits 96.
7. Record the host, its grammar and its log location in `AGENTS.md` and this
   ADR's widening ladder.

Revocation stays one line: delete the `authorized_keys` entry, then the key file
on the volume. No deploy, no rebuild.