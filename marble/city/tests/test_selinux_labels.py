"""SELinux volume labels (bead home-manager-832c.11.19.3.1).

loving-kypris runs SELinux permissive. Each container gets random MCS
categories per run, so a volume it writes must be relabelled for it (:Z) or
shared (:z), else the denials that permissive mode only logs today would break
the unit under enforcing. Every label pinned here was proven by AVC denials on
2026-12-01 (journalctl _TRANSPORT=audit, grouped by container and target):
- unlabelled (data_home_t / user_home_t) or stale-category private volumes:
  joshu, miniflux-db, vaultwarden, blot-redis, forgejo-runner, foundryvtt,
  ignis (obsidian app, data), tdarr-node (logs, configs; the last two found
  on 2026-12-02 by the staged rollout; plugins was added on 2026-12-12 with
  :Z like its siblings, bead home-manager-zv28.9);
- the calendar feed/state volumes are shared by calino and three sync units,
  and their :Z relabelled them away from each other;
- zerobyte reads every volume for backups: it runs without SELinux separation
  rather than relabelling volumes that belong to other units.
"""
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QUADLETS = REPO / "openclaw.quadlets"


def sections():
    return QUADLETS.read_text().split("\n---\n")


def section(name):
    for chunk in sections():
        if f"# FileName={name}\n" in chunk:
            return chunk
    raise AssertionError(f"no quadlet section for {name}")


def volumes(chunk):
    """Volume= source -> its options ('' when none)."""
    out = {}
    for line in chunk.splitlines():
        if line.startswith("Volume="):
            parts = line.split("=", 1)[1].split(":")
            out[parts[0]] = parts[2] if len(parts) > 2 else ""
    return out


def flags(options):
    return set(options.split(",")) if options else set()


# (unit, volume): a unit may own several private volumes.
PRIVATE = [(u, v) for u, vs in {
    "joshu": "openclaw_joshu_data",
    "miniflux-db": "openclaw_miniflux_db_data_pg19",
    "vaultwarden": "openclaw_vaultwarden_data",
    "blot-redis": "openclaw_blot_redis_data",
    "forgejo-runner": "openclaw-docker_runner_data",
    "foundryvtt": "openclaw-docker_foundryvtt_data",
    "ignis": ("openclaw_ignis_obsidian_app", "openclaw_ignis_data"),
    "tdarr-node": ("openclaw_tdarr_node_logs", "openclaw_tdarr_node_configs",
                   "openclaw_tdarr_node_plugins"),
}.items() for v in ((vs,) if isinstance(vs, str) else vs)]
SHARED = {
    "calino": ["openclaw_calendar_feed"],
    "ballet-sync": ["openclaw_calendar_feed", "openclaw_calendar_state"],
    "ballet-sync-level-2": ["openclaw_calendar_feed", "openclaw_calendar_state"],
    "core-elegance-sync": ["openclaw_calendar_feed", "openclaw_calendar_state"],
}


class SelinuxVolumeLabels(unittest.TestCase):
    def test_private_volumes_are_relabelled_for_their_unit(self):
        for unit, vol in PRIVATE:
            with self.subTest(unit=unit):
                self.assertIn("Z", flags(volumes(section(unit))[vol]))

    def test_private_volumes_have_exactly_one_unit(self):
        # :Z on a volume two containers mount locks one of them out.
        for unit, vol in PRIVATE:
            with self.subTest(vol=vol):
                users = [c for c in sections() if vol in volumes(c)]
                self.assertEqual(len(users), 1, vol)

    def test_shared_calendar_volumes_use_the_shared_label(self):
        for unit, vols in SHARED.items():
            mounted = volumes(section(unit))
            for vol in vols:
                with self.subTest(unit=unit, vol=vol):
                    self.assertIn("z", flags(mounted[vol]))
                    self.assertNotIn("Z", flags(mounted[vol]))

    def test_no_volume_mounted_by_two_units_is_relabelled_private(self):
        users = {}
        for chunk in sections():
            for vol, options in volumes(chunk).items():
                users.setdefault(vol, []).append(flags(options))
        for vol, opts in users.items():
            if len(opts) > 1:
                with self.subTest(vol=vol):
                    self.assertFalse(any("Z" in o for o in opts), vol)

    def test_backup_reader_runs_without_selinux_separation(self):
        chunk = section("zerobyte")
        self.assertIn("SecurityLabelDisable=true", chunk.splitlines())
        # It must not relabel the volume tree it reads.
        self.assertEqual(flags(volumes(chunk)["/var/mnt/data/containers/storage/volumes"]), {"ro"})


if __name__ == "__main__":
    unittest.main()
