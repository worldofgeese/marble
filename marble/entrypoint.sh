#!/usr/bin/bash
# Marble's entrypoint: identity, Forgejo credentials and the supervisor config,
# then the command (gc supervisor run). It runs at every start, and every step
# is idempotent. Secrets are files under /run/secrets, never variables.
# openclaw.quadlets bind-mounts this file from the checkout over the image copy.
set -euo pipefail

name=Marble
email=marble@loving-kypris.hound-celsius.ts.net
forge=paphos.hound-celsius.ts.net

git config --global user.name "$name"
git config --global user.email "$email"
git config --global beads.role maintainer
# git over HTTPS to Forgejo as user marble; the helper reads the token at use time.
git config --global "credential.https://$forge.helper" \
  '!f() { test "$1" = get || exit 0; echo username=marble; echo "password=$(cat /run/secrets/marble_forgejo_token)"; }; f'

for kv in "user.name=$name" "user.email=$email" metrics.disabled=true versioncheck.disabled=true; do
  key=${kv%%=*} value=${kv#*=}
  if [ "$(dolt config --global --get "$key" 2>/dev/null || true)" != "$value" ]; then
    dolt config --global --unset "$key" >/dev/null 2>&1 || true
    dolt config --global --add "$key" "$value" >/dev/null
  fi
done

# fj keeps its token in its own store; refresh it from the secret. Forgejo
# being unreachable must not stop the factory from starting.
fj -H "$forge" auth logout "$forge" >/dev/null 2>&1 || true
timeout 60 fj -H "$forge" auth add-key </run/secrets/marble_forgejo_token >/dev/null \
  || echo "marble-entrypoint: fj login failed; run it again by restarting" >&2
# fj-ex 0.1.12 reads fj's token store from its pre-0.7 location.
install -d -m 0700 "$HOME/.local/share/Cyborus/forgejo-cli/data"
ln -sfn ../../../forgejo-cli/keys.json "$HOME/.local/share/Cyborus/forgejo-cli/data/keys.json"

# Block accidental direct commits on main in Marble's shared clones: the state
# repo's /srv/marble/openclaw-config and, after the split (ADR-0015 step 6),
# Marble's own /srv/marble/marble. Every write step (apply, factory-build,
# factory-packs, undo) uses a worktree. Escape hatch: MARBLE_ALLOW_MAIN_COMMIT=1.
for clone in /srv/marble/openclaw-config /srv/marble/marble; do
  [ -d "$clone/.git/hooks" ] || continue
  cat > "$clone/.git/hooks/pre-commit" <<HOOK
#!/usr/bin/bash
top="\$(git rev-parse --show-toplevel 2>/dev/null || true)"
branch="\$(git symbolic-ref --short HEAD 2>/dev/null || true)"
if [ "\$top" = "$clone" ] && [ "\$branch" = "main" ] && [ "\${MARBLE_ALLOW_MAIN_COMMIT:-0}" != "1" ]; then
  echo "marble: refusing direct commit on $clone main — commit in your assigned worktree instead" >&2
  exit 1
fi
HOOK
  chmod 0755 "$clone/.git/hooks/pre-commit"
done

install -d -m 0700 "$HOME/.gc"
install -m 0600 /etc/marble/supervisor.toml "$HOME/.gc/supervisor.toml"

# The supervisor writes its whole log (API requests, cache reconciles, pool
# checks) to stderr, which Podman's journald driver files at priority err: ~21,000
# lines a day drowned journalctl -p err. Its log goes to stdout, priority info;
# `gc supervisor logs` and `podman logs` are unchanged (bead home-manager-832c.11.19).
# A unit that overrides the command with nothing still starts the supervisor.
[ "$#" -gt 0 ] || set -- gc supervisor run
exec "$@" 2>&1
