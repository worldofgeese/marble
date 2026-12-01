#!/usr/bin/env bash
# Marble's read-only forced command on mother (ADR-0005; bead
# home-manager-832c.12.1). Installed as ~taohansen/.local/bin/marble-host-shell.sh
# and named by the single command= option on mother's authorized_keys line for
# marble@loving-kypris.
#
# This is not a shell. It admits a fixed read-only grammar and runs the matching
# argv directly, so no quote, pipe or redirection ever reaches one. Anything
# outside the grammar exits 96 and never runs. Every request is logged once,
# after the decision and before anything runs: an allowed line just before the
# exec, a refused line in place of it.
#
# Log lines: <UTC timestamp> <remote user> <command>; a refusal appends
# " (refused: <reason>)". CR, LF and backslash in the command are written as
# \r, \n and \\, so one request is always one line. Each line goes to the host
# journal under tag marble-ro (owner-readable on mother with
# `sudo journalctl -t marble-ro --no-pager`; Marble's key cannot reach it) and
# to marble-remote.log two directories above this script (~/marble-remote.log
# when installed as ~/.local/bin/marble-host-shell.sh). The log path is fixed by
# where the script lives, never by the environment.
#
# The private key is Marble's own, at /srv/marble/state/ssh/id_ed25519 inside the
# container. This file is the other half of that credential; changing the
# grammar is an owner act on mother, not a city change.

set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P) || here=/nonexistent
log=$here/../../marble-remote.log

user=$(id -un 2>/dev/null || echo unknown)
cmd=${SSH_ORIGINAL_COMMAND-}

# One request, one line: escape the characters that could start a forged one.
escape() {
  local s=${1//\\/\\\\}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  printf '%s' "$s"
}

logline() {
  local line
  line=$(escape "$1")
  logger -t marble-ro -p auth.info -- "$user $line" 2>/dev/null || true
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$user" "$line" \
    >>"$log" 2>/dev/null || true
}

refuse() {
  logline "${cmd:-<empty>} (refused: $1)"
  printf 'marble: refused: %s\n' "$1" >&2
  exit 96
}

# No interactive shell: the key is a command credential, not a login.
[ -n "$cmd" ] || refuse "an interactive shell is not part of the grammar"

# Refuse shell metacharacters before tokenising. This is belt and braces: argv
# is executed without a shell, but a metacharacter means the caller expected one.
case $cmd in
  *';'*|*'&'*|*'|'*|*'>'*|*'<'*|*'$'*|*'`'*|*$'\n'*|*$'\r'*)
    refuse "shell metacharacters are not part of the grammar" ;;
esac

read -r -a argv <<< "$cmd"
[ "${#argv[@]}" -ge 1 ] || refuse "empty command"
prog=${argv[0]}
rest=("${argv[@]:1}")

unit_ok() {
  case $1 in
    ''|-*|*[!A-Za-z0-9@._:-]*) return 1 ;;
  esac
  return 0
}

df_ok() {
  local arg path=0
  for arg in "$@"; do
    case $arg in
      -h|-k|-P|-T|-i) ;;
      /*) [ "$path" -eq 0 ] || return 1; path=1 ;;
      *) return 1 ;;
    esac
  done
  return 0
}

free_ok() {
  case $# in
    0) return 0 ;;
    1) case $1 in -b|-k|-m|-g|-h|-t) return 0 ;; *) return 1 ;; esac ;;
    *) return 1 ;;
  esac
}

uname_ok() {
  case $# in
    0) return 0 ;;
    1) case $1 in -a|-s|-r|-m|-n|-srm|-rs|-rsm) return 0 ;; *) return 1 ;; esac ;;
    *) return 1 ;;
  esac
}

systemctl_ok() {
  [ "$#" -eq 2 ] || return 1
  [ "$1" = is-active ] || return 1
  unit_ok "$2"
}

journal_ok() {
  local unit='' lines='' nopager=0
  while [ "$#" -gt 0 ]; do
    case $1 in
      -u)
        [ -z "$unit" ] && [ "$#" -ge 2 ] || return 1
        unit=$2; shift 2 ;;
      -n)
        [ -z "$lines" ] && [ "$#" -ge 2 ] || return 1
        lines=$2; shift 2 ;;
      --no-pager) nopager=1; shift ;;
      *) return 1 ;;
    esac
  done
  [ "$nopager" -eq 1 ] || return 1
  unit_ok "$unit" || return 1
  case $lines in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$lines" -ge 1 ] && [ "$lines" -le 500 ]
}

podman_ok() {
  [ "$#" -ge 1 ] && [ "$1" = ps ] || return 1
  shift
  case $# in
    0) return 0 ;;
    1) case $1 in -a|--all|--no-trunc) return 0 ;; esac ;;
  esac
  return 1
}

cat_ok() {
  [ "$#" -eq 1 ] || return 1
  case $1 in
    /etc/os-release|/usr/lib/os-release|/etc/hostname|/etc/hosts|\
    /etc/VERSION|/etc.defaults/VERSION|/proc/loadavg|/proc/meminfo|\
    /proc/uptime|/proc/cpuinfo|/proc/version) return 0 ;;
  esac
  return 1
}

case $prog in
  df) df_ok "${rest[@]}" || refuse "df takes -h -k -P -T -i and one absolute path" ;;
  free) free_ok "${rest[@]}" || refuse "free takes one of -b -k -m -g -h -t" ;;
  uptime) [ "${#rest[@]}" -eq 0 ] || refuse "uptime takes no arguments" ;;
  uname) uname_ok "${rest[@]}" || refuse "uname takes -a -s -r -m -n -srm -rs -rsm" ;;
  systemctl) systemctl_ok "${rest[@]}" ||
    refuse "systemctl is limited to 'is-active <unit>' (no --user, no restart)" ;;
  journalctl) journal_ok "${rest[@]}" ||
    refuse "journalctl is limited to -u <unit> -n <1-500> --no-pager" ;;
  podman) podman_ok "${rest[@]}" ||
    refuse "podman is limited to 'ps [-a|--all|--no-trunc]'" ;;
  cat) cat_ok "${rest[@]}" ||
    refuse "cat is limited to /etc/os-release-class reads" ;;
  *) refuse "'$prog' is not in the read-only grammar" ;;
esac

logline "$cmd"
exec "$prog" "${rest[@]}"
