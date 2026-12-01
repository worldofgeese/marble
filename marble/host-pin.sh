#!/usr/bin/env bash
# Pin the code that loving-kypris's host units run (bead home-manager-832c.11.18).
#
# The host timers (db-logical-backup, db-restore-test, marble-watchdog,
# deadman-heartbeat, fleet-tmp-clean) used to start scripts straight from the ~/openclaw-config
# working tree, so a stray edit or a pull caught half-way changed what a
# backup or the watchdog ran, with no commit to name. They now run from
#
#   ~/.local/share/openclaw-host/current -> <sha>/
#
# a read-only copy of one commit, written with `git archive` from the
# repository's objects: an uncommitted file in the checkout never reaches it.
# Every deploy runs this script after its fast-forward (deploy.py host_script,
# and the manual deploy in AGENTS.md "Host units run a pinned commit"), so the
# symlink names the commit that was deployed and `history` records each pin.
#
# Usage: host-pin.sh [REV]    pin REV (default HEAD) and print "pinned <sha>"
#        host-pin.sh --check  exit 0 when current pins the checkout's HEAD
#
# Why a script and not a systemd primitive: systemd has no "run this commit"
# directive, and the deploy step and the manual deploy must pin the same way.
# Environment (tests): OPENCLAW_REPO, OPENCLAW_PIN_ROOT, OPENCLAW_PIN_KEEP.
set -euo pipefail

repo=${OPENCLAW_REPO:-$HOME/openclaw-config}
root=${OPENCLAW_PIN_ROOT:-$HOME/.local/share/openclaw-host}
keep=${OPENCLAW_PIN_KEEP:-5}

if [ "${1:-}" = --check ]; then
  head=$(git -C "$repo" rev-parse --verify 'HEAD^{commit}')
  pinned=$(cat "$root/current/.pinned-sha" 2>/dev/null || echo none)
  if [ "$pinned" = "$head" ]; then
    echo "pinned $pinned (HEAD)"
    exit 0
  fi
  echo "pinned $pinned, HEAD $head"
  exit 1
fi

sha=$(git -C "$repo" rev-parse --verify "${1:-HEAD}^{commit}")
mkdir -p "$root"
dir=$root/$sha
if [ ! -f "$dir/.pinned-sha" ]; then
  tmp=$(mktemp -d "$root/.tmp.XXXXXX")
  trap 'chmod -R u+w "$tmp" 2>/dev/null; rm -rf "$tmp"' EXIT
  git -C "$repo" archive --format=tar "$sha" | tar -x -C "$tmp"
  printf '%s\n' "$sha" >"$tmp/.pinned-sha"
  if [ -e "$dir" ]; then chmod -R u+w "$dir"; rm -rf "$dir"; fi
  mv -T "$tmp" "$dir"
  trap - EXIT
fi
# Read-only: a hand edit in the pinned copy fails instead of running.
chmod -R a-w "$dir"
touch -c -h "$dir"
ln -sfn "$sha" "$root/.current.tmp"
mv -T "$root/.current.tmp" "$root/current"
printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$sha" >>"$root/history"

# Keep the newest $keep pins (the current one always), newest first by mtime.
n=0
while IFS= read -r old; do
  [ "$old" = "$sha" ] && continue
  n=$((n + 1))
  [ "$n" -lt "$keep" ] && continue
  chmod -R u+w "$root/$old"
  rm -rf "${root:?}/$old"
done < <(cd "$root" && ls -1t | grep -E '^[0-9a-f]{40}$' || true)

echo "pinned $sha"
