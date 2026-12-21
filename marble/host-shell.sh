#!/usr/bin/bash
# Forced command for Marble's SSH key (~/.ssh/authorized_keys.d/marble on
# loving-kypris). It records each command in the host journal, tagged marble,
# with any secret in it redacted, and then runs it unchanged, interactive shells included. It limits nothing:
# the factory's shell is unrestricted (Forgejo issue #10, "Host access").
# Read the record with: journalctl -t marble -g "^ssh: "
cmd=${SSH_ORIGINAL_COMMAND-}
# A secret on the command line must not reach the log: on 2026-12-21 a fault
# agent ran `env SWAMP_API_KEY=<the key> ...` ten times and the key landed in
# the journal. A NAME=value whose NAME ends in KEY, TOKEN, SECRET, PASSWORD,
# PASSWD or PAT, a Bearer/Basic/token credential, and a known token prefix are
# logged as <redacted>; the command itself still runs unchanged.
redact() {
  printf '%s' "$1" | sed -E \
    -e "s/(^|[^A-Za-z0-9_])([A-Za-z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PAT))=(\"[^\"]*\"|'[^']*'|[^[:space:];&|]+)/\1\2=<redacted>/g" \
    -e "s/((Bearer|Basic|token) )[A-Za-z0-9._~+\/=-]{12,}/\1<redacted>/g" \
    -e "s/(swamp|ghp|gho|ghs|ghu|github_pat|xoxb|xoxp|glpat)_[A-Za-z0-9_-]{12,}/\1_<redacted>/g" \
    -e "s/sk-[A-Za-z0-9_-]{20,}/sk-<redacted>/g"
}
if [ -z "$cmd" ]; then
  logger -t marble --size 65536 -- "ssh: interactive shell"
  exec bash -l
fi
logger -t marble --size 65536 -- "ssh: $(redact "$cmd")"
exec bash -c "$cmd"
