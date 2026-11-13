#!/usr/bin/bash
# Apply the city config tracked in openclaw-config (marble/city/) to Marble's
# live city, inside the container. Nothing is edited only in the volume
# (Forgejo issue #17): change marble/city/ in git, pull it into the factory's
# clone, then run this.
#
#   city-apply.sh          copy changed files, remove files no longer tracked,
#                          then `gc reload`
#   city-apply.sh --check  list live files that differ from git; exit 1 if any
#   city-apply.sh --init   first time only: copy, then `gc init --preserve-existing`
set -euo pipefail

repo=${MARBLE_REPO:-/srv/marble/openclaw-config}
city=${MARBLE_CITY:-/srv/marble/city}
src=marble/city
manifest=$city/.marble-applied
mode=${1:-apply}
case "$mode" in apply|--check|--init) ;; *) echo "usage: city-apply.sh [--check|--init]" >&2; exit 2 ;; esac

cd "$repo"
mapfile -t tracked < <(git ls-files "$src" | sed "s|^$src/||")
[ "${#tracked[@]}" -gt 0 ] || { echo "no tracked files under $src" >&2; exit 2; }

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
printf '%s\n' "${tracked[@]}" > "$manifest"

case "$mode" in
  --init) cd "$city" && gc init --name marble --file "$city/city.toml" --preserve-existing --skip-provider-readiness "$city" ;;
  apply) if [ "$changed" = 1 ]; then gc --city "$city" reload; else echo "nothing to apply"; fi ;;
esac
