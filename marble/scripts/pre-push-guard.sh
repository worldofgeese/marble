#!/usr/bin/env bash
# Pre-push guardrail for openclaw-config (bead home-manager-669d).
# Blocks direct pushes from the live host checkout (~/openclaw-config) and
# blocks pushing to main while a Marble maintenance pass is open.
set -euo pipefail

top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
live="$HOME/openclaw-config"
if [ "$(readlink -f "$top")" = "$(readlink -f "$live" 2>/dev/null || echo "$live")" ]; then
  echo "pre-push-guard: refusing push from live host checkout $live (use ~/fleet/<name>/)" >&2
  exit 1
fi

if command -v podman >/dev/null 2>&1 && podman container exists marble 2>/dev/null; then
  open_passes=$(podman exec marble bash -lc "cd /srv/marble/city && gc list --status in_progress --json 2>/dev/null" 2>/dev/null || true)
  if echo "$open_passes" | grep -q "maintenance-pass"; then
    echo "pre-push-guard: refusing push while a Marble maintenance pass is in_progress" >&2
    exit 1
  fi
fi
