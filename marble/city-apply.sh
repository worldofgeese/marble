#!/usr/bin/bash
# Apply the city config tracked in openclaw-config (marble/city/) to Marble's
# live city, inside the container. Nothing is edited only in the volume
# (Forgejo issue #17): change marble/city/ in git, push it, then run this.
#
#   city-apply.sh [--check|--init] [SOURCE]
#
# SOURCE is the git checkout to apply from. It defaults to $MARBLE_SRC, and
# otherwise to this script's own checkout (the directory above marble/), so a
# hand-run from a clone applies that clone. Deploy passes the pass's pushed
# worktree with MARBLE_SRC and its pushed commit with MARBLE_SRC_SHA; the
# shared factory clone can lag main and must never be applied by accident
# (2026-11-28: the live city ran an old factory-upgrade.py because this script
# changed into it).
#
#   city-apply.sh          copy changed files, remove files no longer tracked,
#                          then `gc reload`
#   city-apply.sh --check  list live files that differ from SOURCE; exit 1 if any
#   city-apply.sh --init   first time only: copy, then `gc init --preserve-existing`
set -euo pipefail

script_src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
city=${MARBLE_CITY:-/srv/marble/city}
src=marble/city
manifest=$city/.marble-applied
mode=${1:-apply}
arg_src=${2:-}
case "$mode" in
  apply|--check|--init) ;;
  *) if [ -d "$mode" ] && [ -z "$arg_src" ]; then arg_src=$mode; mode=apply
     else echo "usage: city-apply.sh [--check|--init] [SOURCE]" >&2; exit 2; fi ;;
esac
repo=${MARBLE_SRC:-${arg_src:-$script_src}}
expected=${MARBLE_SRC_SHA:-}

[ -d "$repo" ] || { echo "source $repo is not a directory" >&2; exit 2; }
top=$(git -C "$repo" rev-parse --show-toplevel 2>/dev/null) || {
  echo "source $repo is not a git checkout; refusing to apply from it" >&2; exit 2; }
[ "$(cd -- "$repo" && pwd -P)" = "$(cd -- "$top" && pwd -P)" ] || {
  echo "source $repo is inside the git checkout $top, not its root; refusing to apply from it" >&2; exit 2; }
head=$(git -C "$repo" rev-parse HEAD)
if [ -n "$expected" ] && [ "$head" != "$expected" ]; then
  echo "source $repo is at $head, not the pushed commit $expected; refusing to apply" >&2
  exit 3
fi

cd "$repo"
mapfile -t tracked < <(git ls-files "$src" | sed "s|^$src/||")
[ "${#tracked[@]}" -gt 0 ] || { echo "no tracked files under $src in $repo" >&2; exit 2; }

changed=0
for rel in "${tracked[@]}"; do
  # A file differs in its content or its mode (an exec order needs its x bit).
  cmp -s "$src/$rel" "$city/$rel" && [ "$(stat -c %a "$src/$rel")" = "$(stat -c %a "$city/$rel")" ] && continue
  changed=1
  if [ "$mode" = --check ]; then
    echo "DRIFT    $rel"
  else
    install -D -m "$(stat -c %a "$src/$rel")" "$src/$rel" "$city/$rel"
    echo "applied  $rel"
  fi
done

# Files applied earlier but no longer tracked: an order left behind would keep firing.
if [ -f "$manifest" ]; then
  while IFS= read -r rel; do
    case "$rel" in ''|'#'*) continue ;; esac
    printf '%s\n' "${tracked[@]}" | grep -qxF -- "$rel" && continue
    [ -e "$city/$rel" ] || continue
    changed=1
    if [ "$mode" = --check ]; then
      echo "UNTRACKED $rel"
    else
      rm -f -- "$city/$rel"
      echo "removed  $rel"
    fi
  done < "$manifest"
fi

if [ "$mode" = --check ]; then
  [ "$changed" = 0 ] && echo "no drift"
  exit "$changed"
fi
# The manifest records the commit the live city now holds, so `--check` and the
# next apply can be traced to a source (deploy reads it through `--check`).
{
  printf '# source %s\n' "$head"
  printf '%s\n' "${tracked[@]}"
} > "$manifest"

case "$mode" in
  --init) cd "$city" && gc init --name marble --file "$city/city.toml" --preserve-existing --skip-provider-readiness "$city" ;;
  apply) if [ "$changed" = 1 ]; then gc --city "$city" reload; else echo "nothing to apply"; fi ;;
esac
