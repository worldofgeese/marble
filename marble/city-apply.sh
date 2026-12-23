#!/usr/bin/bash
# Apply the city config tracked in Marble's own repository, kypris/marble
# (marble/city/; in kypris/openclaw-config until ADR-0015 step 6), to Marble's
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

# Apply the commit, never the working tree (home-manager-832c.5.10): a model
# session still writing in the worktree must not ship uncommitted edits under
# $head's name. The files come from `git archive $head`, unpacked with the
# umask like a checkout, so --check compares the live city with the commit too.
cd "$repo"
mapfile -t tracked < <(git ls-tree -r --name-only "$head" -- "$src" | sed "s|^$src/||")
[ "${#tracked[@]}" -gt 0 ] || { echo "no tracked files under $src in $repo at $head" >&2; exit 2; }
if [ -n "$(git status --porcelain --untracked-files=no -- "$src")" ]; then
  echo "note: $repo has uncommitted changes under $src; they are not applied, $head is" >&2
fi
tree=$(mktemp -d)
trap 'rm -rf -- "$tree"' EXIT
git archive --format=tar "$head" -- "$src" | tar -x --no-same-owner --no-same-permissions -C "$tree"
src=$tree/$src

# [events.rotation] in city.toml is read at start, not on `gc reload`.
rotation() { [ -f "$1" ] && awk '/^\[/{on=($0=="[events.rotation]")} on' "$1"; }
restart=0
[ "$(rotation "$src/city.toml")" = "$(rotation "$city/city.toml")" ] || restart=1

changed=0
# An apply that stopped before its gc reload finished leaves this marker: the
# files may match while the live gc still runs the old config. Apply again.
if [ -f "$manifest.applying" ]; then
  changed=1
  echo "PARTIAL  the last apply did not finish ($(sed -n 's/^# source //p' "$manifest.applying"))"
fi
if [ "$mode" != --check ]; then
  # Mark partial before mutating live city so a mid-copy failure never leaves
  # a half-applied city claiming the previous clean commit (home-manager-832c.5.10.2).
  mkdir -p "$city"
  printf '# status partial\n# source %s\n' "$head" > "$manifest.applying"
fi
for rel in "${tracked[@]}"; do
  src_file="$src/$rel"
  # Preserve live operator/safety `suspended = true` on agents/*/agent.toml when
  # the tracked file sets no `suspended` key (home-manager-kt9s).
  if [[ "$rel" == agents/*/agent.toml ]] && [ -f "$city/$rel" ] \
     && grep -Eq '^[[:space:]]*suspended[[:space:]]*=[[:space:]]*true\b' "$city/$rel" \
     && ! grep -Eq '^[[:space:]]*suspended[[:space:]]*=' "$src_file"; then
    merged="$tree/merged-${rel//\//_}"
    cp "$src_file" "$merged"
    printf '\nsuspended = true\n' >>"$merged"
    chmod "$(stat -c %a "$src_file")" "$merged"
    src_file="$merged"
  fi
  # Gas City projects mcp/*.toml into live opencode.json and writes it mode 0600
  # on `gc reload`, so compare opencode.json ignoring the runtime-managed `mcp` key.
  if [ "$rel" = "opencode.json" ] && [ -f "$city/$rel" ]; then
    if python3 -c '
import json, sys
a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
a.pop("mcp", None)
b.pop("mcp", None)
sys.exit(0 if a == b else 1)
' "$src_file" "$city/$rel" 2>/dev/null; then
      continue
    fi
  fi
  # A file differs in its content or its mode (an exec order needs its x bit).
  cmp -s "$src_file" "$city/$rel" && [ "$(stat -c %a "$src_file")" = "$(stat -c %a "$city/$rel")" ] && continue
  changed=1
  if [ "$mode" = --check ]; then
    echo "DRIFT    $rel"
  else
    install -D -m "$(stat -c %a "$src_file")" "$src_file" "$city/$rel"
    echo "applied  $rel"
  fi
done

# Files applied earlier but no longer tracked: an order left behind would keep firing.
# A lookup table, not `printf | grep -q`: under pipefail grep's early exit
# SIGPIPEs printf, which read as "not tracked" and removed a tracked file
# (assets/runner.yaml, 2026-12-01).
declare -A is_tracked=()
for rel in "${tracked[@]}"; do is_tracked["$rel"]=1; done
if [ -f "$manifest" ]; then
  while IFS= read -r rel; do
    case "$rel" in ''|'#'*) continue ;; esac
    case "$rel" in /*|..|../*|*/../*|*/..) echo "skipped  $rel: not a path inside the city" >&2; continue ;; esac
    [ -n "${is_tracked["$rel"]:-}" ] && continue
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
case "$mode" in
  --init) (cd "$city" && gc init --name marble --file "$city/city.toml" --preserve-existing --skip-provider-readiness "$city") ;;
  apply) if [ "$changed" = 1 ]; then gc --city "$city" reload; else echo "nothing to apply"; fi ;;
esac
# The manifest records the commit the live city now holds, so `--check` and the
# next apply can be traced to a source (deploy reads it through `--check`). It
# is written, and the partial marker removed, only once gc has the new config.
{
  printf '# source %s\n' "$head"
  printf '%s\n' "${tracked[@]}"
} > "$manifest.tmp" && mv -f "$manifest.tmp" "$manifest" && rm -f "$manifest.applying"
if [ "$restart" = 1 ]; then
  echo "restart needed: [events.rotation] in city.toml changed, and gc reads it only at start"
fi
# Beside the city (/srv/marble/small-model live), never a fixed path: a test
# that points MARBLE_CITY at a scratch city must not write the live file.
small_model=$(dirname -- "$city")/small-model
if [ ! -f "$small_model" ] && [ -d "$(dirname -- "$city")" ]; then
    printf "%s\n" "omniroute/groq/openai/gpt-oss-120b" > "$small_model"
fi
