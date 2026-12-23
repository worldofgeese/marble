#!/usr/bin/env bash
# Marble's login shim on mother (ADR-0007, bead home-manager-832c.12.23;
# formerly ADR-0005's read-only forced command). Installed as
# ~taohansen/.local/bin/marble-host-shell.sh and named by the command= option on
# mother's authorized_keys line for marble@loving-kypris.
#
# It logs, it does not filter. Every request is written once, then run
# unchanged as taohansen through bash, interactive logins included, exactly as
# the owner's own key would run it. Marble has the owner's reach on mother
# (ADR-0007): sudo, docker, writes, restarts. What stays is the record, so she
# and the owner can reconstruct what happened, and the from= pin on the key line,
# which only stops a stolen copy of the key being used from anywhere else.
#
# Log lines: <UTC timestamp> <remote user> <command>. CR, LF and backslash in
# the command are written as \r, \n and \\, so one request is always one line.
# Each line goes to the host journal under tag marble-ro (syslog-ng copies it to
# the root-owned append-only /volume1/homes/.marble-audit/marble-ro.log, rule
# marble/mother/marble-ro.syslog-ng.conf) and to marble-remote.log two
# directories above this script (~/marble-remote.log when installed as
# ~/.local/bin/marble-host-shell.sh). The log path is fixed by where the script
# lives, never by the environment. An interactive login logs
# "<interactive shell>" and then each command line the shell runs, through
# PROMPT_COMMAND, which calls this script with --log-shell-line so the line is
# redacted and escaped like any request.
#
# Two conveniences, neither a restriction:
# - DSM keeps docker off sshd's PATH, so ContainerManager's bin directory is
#   appended to PATH when it exists.
# - Compatibility with the survey step (marble/city/assets/steps/mother.py),
#   which predates ADR-0007 and sends bare `journalctl ...` and `tail ...`:
#   DSM lets only root and group log read the journal and /var/log, so a command
#   whose first word is journalctl or tail runs as `sudo -n <command>`. Marble may
#   call sudo herself for anything else.

set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P) || here=/nonexistent
log=$here/../../marble-remote.log

user=$(id -un 2>/dev/null || echo unknown)
cmd=${SSH_ORIGINAL_COMMAND-}

docker_bin=${MARBLE_DOCKER_BIN_DIR:-/var/packages/ContainerManager/target/usr/bin}
if [ -d "$docker_bin" ]; then
  PATH=$PATH:$docker_bin
  export PATH
fi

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
# One request, one line: escape the characters that could start a forged one.
escape() {
  local s=${1//\\/\\\\}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  printf '%s' "$s"
}

logline() {
  local line
  line=$(escape "$(redact "$1")")
  logger -t marble-ro -p auth.info -- "$user $line" 2>/dev/null || true
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$user" "$line" \
    >>"$log" 2>/dev/null || true
}

# An interactive shell's PROMPT_COMMAND calls back here for each command line,
# so that line is redacted and escaped exactly as a request is.
if [ "${1-}" = --log-shell-line ]; then
  logline "shell: ${MARBLE_SHELL_LINE-}"
  exit 0
fi
if [ -z "$cmd" ]; then
  logline "<interactive shell>"
  # Each command an interactive shell runs is logged the same way.
  export MARBLE_REMOTE_LOG_FILE=$log
  export MARBLE_HOST_SHELL=$here/${BASH_SOURCE[0]##*/}
  export PROMPT_COMMAND='__m=$(HISTTIMEFORMAT= history 1 | sed "s/^ *[0-9]* *//"); [ -n "$__m" ] && [ "$__m" != "${__m_last-}" ] && MARBLE_SHELL_LINE=$__m bash "$MARBLE_HOST_SHELL" --log-shell-line; __m_last=$__m'
  exec bash -l
fi

logline "$cmd"

read -r first _ <<< "$cmd"
case $first in
  journalctl|tail) exec bash -c "sudo -n $cmd" ;;
esac
exec bash -c "$cmd"
