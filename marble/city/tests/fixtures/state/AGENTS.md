# AGENTS.md -- openclaw-config

> Host-side management guide and invariant router for the `openclaw-config` stack on `loving-kypris`.
> Fedora CoreOS, rootless Podman 5.8+, managed via **Podman Quadlets**.
> Detailed architecture lives in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); service runbooks live in [docs/runbooks/](docs/runbooks/).

---

## Agent skills

### Issue tracker

Issues and specs live in Forgejo at `kypris/openclaw-config`.
Before reading or changing issues, read [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md)
for API access and temporary-token cleanup.

### Triage labels

Before triaging an issue, read [docs/agents/triage-labels.md](docs/agents/triage-labels.md)
for the five canonical labels.

### Domain docs

This repository uses a single domain context.
Before exploring or recording domain decisions, read [docs/agents/domain.md](docs/agents/domain.md)
for glossary and ADR conventions.
For Marble's authority, architecture, and "Queen of the Homelab" vision, start with
[ADR-0006](docs/adr/0006-marble-files-requests-against-itself.md),
[ADR-0007](docs/adr/0007-marble-acts-with-the-owners-trust.md),
[ADR-0008](docs/adr/0008-queen-of-the-homelab-nativemaxx-vision.md),
[ADR-0011](docs/adr/0011-hexagonal-architecture-for-marble-core.md) (Hexagonal `marble_core` & AST boundary guard),
[ADR-0012](docs/adr/0012-tiered-free-model-inference-routing.md) (3-tier free-model routing), and
[ADR-0015](docs/adr/0015-marble-repo-governed-by-decapod.md) (Marble's software moves to its own repository under Decapod).

---

---

## Hard Invariants (Never Violate)

1. **`openclaw.quadlets` is the single source of truth.** Never hand-edit installed quadlets without copying the change into `openclaw.quadlets`, and **never** run `podman quadlet rm` on a bundle file (it deletes `.openclaw.app`). Use `./quadlet-drift.py --prune` after `podman quadlet install openclaw.quadlets --replace`.
2. **Pin host commits right after pulling.** Host systemd units run from `~/.local/share/openclaw-host/current/`, not `~/openclaw-config`. Always run `host/host-pin.sh` immediately after `git pull --ff-only`.
3. **Never run `podman system check` on `loving-kypris`.** See [docs/runbooks/quadlets-and-host.md](docs/runbooks/quadlets-and-host.md).
4. **`/tmp` is RAM.** Agents and fleet workers must never use `/tmp` as scratch space. See [docs/runbooks/quadlets-and-host.md](docs/runbooks/quadlets-and-host.md).
5. **Adding `Secret=` requires container recreation**, not just reload/restart. Never resolve secret values into prompt text (ADR-0003). See [docs/runbooks/secrets-and-operations.md](docs/runbooks/secrets-and-operations.md).
6. **OmniRoute-only free inference (ADR-0003 & ADR-0012).** `marble` must never mount raw upstream provider API keys (`groq_api_key`, etc.). All free inference and auxiliary models (e.g. Groq Whisper STT) route through OmniRoute.
7. **Images float; never pin one.** Every image that is not a database follows its moving tag, and so does every base image (owner policy, 2026-11-27: "Images: floating tags, no pins" in [docs/runbooks/marble.md](docs/runbooks/marble.md)). Never freeze an image with an exact tag, a digest, `Pull=missing` or a skipped rebuild; a `# marble-hold:` line is the only exception.
8. **Hexagonal boundaries (ADR-0011).** Pure business logic belongs in `marble/city/assets/marble_core/domain/` with zero I/O imports (enforced by `test_hex_boundaries.py`).
9. **Never remove an `# owner-keep:` setting.** A token an `# owner-keep:` line keeps stays in its unit section; only the owner edits the marker, and Marble's push step refuses a change that drops either (`owner_keep_refused`). See [docs/runbooks/marble.md](docs/runbooks/marble.md).

---

## Documentation Map (Read On Demand)

Do not load unrelated runbooks into context. Open only the file matching the subsystem you are changing:

| Topic / Subsystem | File |
| --- | --- |
| System topology, service table, repo layout, network, firewalld, hexagonal core, fitness guards | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Quadlet host alerts (`fleet-alert@`), host-file drift, OS updates, Storage/`podman system check`, `/tmp` RAM, reboot safeguards, Mother SSH | [docs/runbooks/quadlets-and-host.md](docs/runbooks/quadlets-and-host.md) |
| Podman secrets, gopass backup/restore, `shared.env`, gateway image/upgrade, journal error budget, OpenClaw admin & ChatGPT pin | [docs/runbooks/secrets-and-operations.md](docs/runbooks/secrets-and-operations.md) |
| Marble Gas City maintenance factory, formulas, dead-man heartbeat, OmniRoute `marble-free` & model endpoints | [docs/runbooks/marble.md](docs/runbooks/marble.md) |
| Joshu box stack, docktail dual services, gbrain→Hermes→chat chain, ArozOS, Hindsight | [docs/runbooks/joshu.md](docs/runbooks/joshu.md) |
| Blot blog platform, Garage S3, Logseq sync & publishing | [docs/runbooks/blot-and-garage.md](docs/runbooks/blot-and-garage.md) |
| Prowlarr (`mother`), Jellyfin (`mother`), Tdarr node, Home Assistant | [docs/runbooks/media-and-home.md](docs/runbooks/media-and-home.md) |
| Zerobyte backup automation | [docs/runbooks/zerobyte.md](docs/runbooks/zerobyte.md) |
| Agent Tincan relay, daily newest-release update, Joshu HTTP MCP bridge | [docs/runbooks/tincan.md](docs/runbooks/tincan.md) |
| Calendar (Calino, Radicale, public class feeds) | [docs/runbooks/calendar.md](docs/runbooks/calendar.md) |
| Architecture Decision Records (`ADR-0001`–`ADR-0013`) & Ubiquitous Language | [docs/adr/](docs/adr/), [GLOSSARY.md](GLOSSARY.md) |

---

## Architecture: Quadlets (not Compose)

This stack uses **Podman Quadlets** -- a single-file bundle that generates systemd units.
The compose.yaml still exists but is **not the primary deployment method**.

### The Quadlets File

`openclaw.quadlets` is the single source of truth. It contains all container
definitions separated by `---` with `# FileName=<name>` headers.

**Deploy changes:**
```bash
cd ~/openclaw-config && git pull --ff-only
host/host-pin.sh                     # prints "pinned <sha>"; see "Host units run a pinned commit"
./quadlet-drift.py                     # must print "no drift", or only your own edits
podman quadlet install openclaw.quadlets --replace
./quadlet-drift.py --prune             # removes the units the bundle no longer holds
systemctl --user daemon-reload
systemctl --user restart <service-name>
```

`--replace` overwrites all existing .container files. After editing the bundle,
always run the full install + daemon-reload.

**A config-only change restarts what reads it.** When a change lands through
Marble's deploy step, it restarts every unit that reads a changed file: a
`Volume=` or `Mount=` host path, an `EnvironmentFile=`, a script a `systemd/user`
unit starts, or the unit's own file under `systemd/user`. It also restarts the
units the change names, but only when the change edits `openclaw.quadlets` or
`systemd/user`. Nothing else restarts, and `Requires=`/`After=` do not cascade. A
oneshot unit on a `.timer` is left to its timer, including a vendor timer the
repo only adds drop-ins to (`podman-auto-update`, `deploy.VENDOR_TIMERS`, bead
home-manager-832c.8.8.1); a oneshot with no timer is started once. 2026-11: a Radicale config change was reported applied with no
restart and crash-looped ~13,650 times before Radicale 3.9.2 was pinned by hand
(home-manager-832c.5.2).

**Removing a section:** `podman quadlet install --replace` leaves installed files whose
section you deleted from the bundle. The drift check shows each one as `EXTRA`: the
app record `.openclaw.app` lists it, but the bundle does not. After the install, run
`./quadlet-drift.py --prune`. It stops the unit of each `EXTRA` file, deletes the file and
removes it from `.openclaw.app`. Then run `systemctl --user daemon-reload`. Marble's deploy
step and `marble-upgrade.py` do the same (issue #232: an undo restarted a removed unit).
Never run `podman quadlet rm` on a file from the bundle: it removes the whole
`.openclaw.app` application. On 2026-11-12 it refused only the running units and deleted
`openclaw-docker-openclaw-gateway.build` and the app record; a full install put them back.

**WARNING:** `podman quadlet install --replace` wipes any labels or flags you
added outside the bundle. The bundle is the only source of truth. If you change an
installed unit by hand (emergency fix), copy the change into the bundle before the
next install. On 2026-11-01 the bundle lagged 14 installed units, and a full install
would have put readeck-db and miniflux-db back on their pre-PG18 volumes.
`quadlet-drift.py` compares every bundle section with the installed file (line endings
ignored). After a reinstall, generated units in `$XDG_RUNTIME_DIR/systemd/generator`
can differ only in option order; that is normal.

### Host units run a pinned commit

`db-logical-backup`, `db-restore-test`, `marble-watchdog`, `deadman-heartbeat`,
`fleet-tmp-clean`, `fleet-alert@`, `host-drift`, `garage-image-update` and `tincan-image-update` run their code from `~/.local/share/openclaw-host/current/`, not from
`~/openclaw-config`. `current` is a symlink to `<sha>/`, a read-only copy of one
commit that `host/host-pin.sh` writes with `git archive`, so an uncommitted file
or a half-done pull in the checkout never changes what a backup or the watchdog
runs (bead home-manager-832c.11.18). Every deploy pins the commit it pulled:
Marble's deploy step runs it right after the fast-forward (exit 14 when it fails);
a manual deploy runs it right after `git pull --ff-only`, before copying units:

```bash
cd ~/openclaw-config && git pull --ff-only && host/host-pin.sh   # prints "pinned <sha>"
host/host-pin.sh --check   # exit 0 when current pins HEAD; else "pinned <a>, HEAD <b>"
cat ~/.local/share/openclaw-host/history   # one "<UTC time> <sha>" line per pin
```

The last five pins are kept. `marble-upgrade.py` moves HEAD without pinning (it
only changes the factory's tag in the bundle), so `--check` may show the pin one
upgrade commit behind HEAD; the next deploy catches up. A unit that runs from the
pin fails loudly when `current` is missing: run `host/host-pin.sh`.
The scripts the host units run live in `host/`, not `marble/` (ADR-0015), with their
tests: `python3 -m unittest discover -s host/tests -t host/tests`.
Two units still run from the checkout, on purpose (bead home-manager-832c.11.18.1):

- `rebuild-local-images` builds from the tree: the `.build` units' contexts are
  `SetWorkingDirectory=/var/home/worldofgeese/openclaw-config...` and `blot/build.sh`
  builds its stub from `blot/`. Pinning only the wrapper would not take the
  working tree out of what it builds.
- `marble-upgrade@` acts on the checkout, and the pass's factory-upgrade step
  fast-forwards it and starts the unit without pinning, so a pinned copy would run
  the previous commit's upgrade code against the new commit's `factory.json`. It
  moves to the pin once that fast-forward (or `marble-upgrade.py`) pins too.

> For `fleet-alert@`, `quadlet-drift.py --host`, and common `podman quadlet` / `systemctl` commands, see [docs/runbooks/quadlets-and-host.md](docs/runbooks/quadlets-and-host.md).
