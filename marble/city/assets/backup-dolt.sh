#!/usr/bin/bash
# Back up Marble's Dolt stores (spec: Forgejo issue #27, "Backups"; built in
# issue #32). The bd pack's mol-dog-backup runs `bd backup sync` for the city's
# store and its rig's into /srv/marble/city/.dolt-backup, a consistent copy that
# the Zerobyte job "Marble Dolt Backup - Daily" backs up; Dolt's live files can
# tear mid-copy. The host timer marble-dolt-backup.timer runs this before
# Zerobyte's nightly jobs. It fails unless every scope synced. MARBLE_CITY is a
# seam for tests/test_backup_dolt.py only (as in marble/city-apply.sh).
set -euo pipefail
cd "${MARBLE_CITY:-/srv/marble/city}"
if ! out=$(gc order run mol-dog-backup 2>&1); then
  printf '%s\n' "$out" >&2
  exit 1
fi
printf '%s\n' "$out"
synced=$(printf '%s\n' "$out" | sed -n 's/.*synced: \([0-9]*\/[0-9]*\).*/\1/p' | tail -n 1)
if [ -z "$synced" ] || [ "${synced%/*}" != "${synced#*/}" ] || [ "${synced#*/}" -lt 2 ]; then
  echo "backup-dolt: not every scope synced (${synced:-no summary})" >&2
  exit 1
fi
