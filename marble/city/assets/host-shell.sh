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
#
# Two verbs run with more than taohansen's own rights, because DSM keeps the data
# root-only (beads home-manager-832c.12.16, .12.17): journalctl reads the journal
# (root and group log only) and tail reads a fixed list of /var/log files (mode
# 0660 system:log). Both run as `sudo -n <absolute binary> <validated argv>`;
# the argv is checked here first, and neither binary writes.
# docker runs as taohansen, who is in group docker; DSM keeps it off sshd's PATH,
# so it is named by its absolute path when that exists.
#
# One write verb (ADR-0005 "First remediation on mother", bead
# home-manager-832c.12.5.1): `docker restart <name>`, exactly one name and no
# flags, only for a name in ALLOW_RESTART below. The wrapper reads the
# container's state itself and restarts only a broken one: status (unhealthy),
# or Exited (n) with n not 0, 137 or 143 (those mean a person stopped it). A
# name with an allowed restart in marble-remote.log within the last 6 hours is
# refused, so a crash loop gets one restart and then a person. The list lives
# here, on mother, so Marble cannot edit it; adding a name is an owner act.

set -u

ALLOW_RESTART=(marble-canary)
RESTART_WINDOW=21600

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

name_ok() {
  [ "${#1}" -le 128 ] || return 1
  case $1 in
    ''|[!A-Za-z0-9]*|*[!A-Za-z0-9_.-]*) return 1 ;;
  esac
  return 0
}

lines_ok() {
  case $1 in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "${#1}" -le 3 ] && [ "$1" -ge 1 ] && [ "$1" -le 500 ]
}

# docker ps [-a|--all] [--no-trunc] [--format json]
# docker logs --tail <1-500> [-t|--timestamps] <container name>
docker_ok() {
  [ "$#" -ge 1 ] || return 1
  local verb=$1 all=0 notrunc=0 format=0 tail='' ts=0 name=''
  shift
  case $verb in
    ps)
      while [ "$#" -gt 0 ]; do
        case $1 in
          -a|--all) [ "$all" -eq 0 ] || return 1; all=1; shift ;;
          --no-trunc) [ "$notrunc" -eq 0 ] || return 1; notrunc=1; shift ;;
          --format)
            [ "$format" -eq 0 ] && [ "$#" -ge 2 ] && [ "$2" = json ] || return 1
            format=1; shift 2 ;;
          *) return 1 ;;
        esac
      done
      return 0 ;;
    logs)
      while [ "$#" -gt 0 ]; do
        case $1 in
          --tail)
            [ -z "$tail" ] && [ "$#" -ge 2 ] || return 1
            tail=$2; shift 2 ;;
          -t|--timestamps) [ "$ts" -eq 0 ] || return 1; ts=1; shift ;;
          -*) return 1 ;;
          *) [ -z "$name" ] || return 1; name=$1; shift ;;
        esac
      done
      lines_ok "$tail" && name_ok "$name" ;;
    *) return 1 ;;
  esac
}

# tail -n <1-500> <one of the DSM logs below>
tail_ok() {
  [ "$#" -eq 3 ] && [ "$1" = -n ] || return 1
  lines_ok "$2" || return 1
  case $3 in
    /var/log/messages|/var/log/kern.log|/var/log/disk.log|\
    /var/log/datascrubbing.log|/var/log/partition.log|/var/log/iscsi.log) return 0 ;;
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

docker_bin() {
  local d=/var/packages/ContainerManager/target/usr/bin/docker
  [ -x "$d" ] || d=docker
  printf '%s' "$d"
}

# docker restart <allowlisted, broken name, not restarted within 6h>
restart_check() {
  local name=$1 n ok=0 cutoff ts who rest status='' found=0 cname cstatus code
  for n in "${ALLOW_RESTART[@]}"; do
    [ "$name" = "$n" ] && ok=1
  done
  [ "$ok" -eq 1 ] ||
    refuse "docker restart is limited to the allowlist (${ALLOW_RESTART[*]})"
  cutoff=$(date -u -d "@$(( $(date -u +%s) - RESTART_WINDOW ))" +%Y-%m-%dT%H:%M:%SZ)
  if [ -r "$log" ]; then
    while read -r ts who rest; do
      [ "$rest" = "docker restart $name" ] || continue
      [[ "$ts" > "$cutoff" || "$ts" = "$cutoff" ]] &&
        refuse "restarted within 6h"
    done <"$log"
  fi
  while IFS=$'\t' read -r cname cstatus; do
    [ "$cname" = "$name" ] || continue
    found=1; status=$cstatus
  done < <("$(docker_bin)" ps -a --no-trunc --format '{{.Names}}	{{.Status}}' 2>/dev/null)
  [ "$found" -eq 1 ] || refuse "no container named $name"
  case $status in
    *'(unhealthy)'*) return 0 ;;
    'Exited ('*)
      code=${status#Exited (}; code=${code%%)*}
      case $code in
        0|137|143) refuse "not broken (exited $code: stopped by a person)" ;;
        ''|*[!0-9]*) refuse "not broken (unreadable status)" ;;
      esac
      return 0 ;;
  esac
  refuse "not broken"
}

if [ "$prog" = docker ] && [ "${rest[0]-}" = restart ]; then
  [ "${#rest[@]}" -eq 2 ] && name_ok "${rest[1]}" ||
    refuse "docker restart takes exactly one allowlisted name and no flags"
  restart_check "${rest[1]}"
  logline "$cmd"
  exec "$(docker_bin)" restart "${rest[1]}"
fi

case $prog in
  df) df_ok "${rest[@]}" || refuse "df takes -h -k -P -T -i and one absolute path" ;;
  free) free_ok "${rest[@]}" || refuse "free takes one of -b -k -m -g -h -t" ;;
  uptime) [ "${#rest[@]}" -eq 0 ] || refuse "uptime takes no arguments" ;;
  uname) uname_ok "${rest[@]}" || refuse "uname takes -a -s -r -m -n -srm -rs -rsm" ;;
  systemctl) systemctl_ok "${rest[@]}" ||
    refuse "systemctl is limited to 'is-active <unit>' (no --user, no restart)" ;;
  journalctl) journal_ok "${rest[@]}" ||
    refuse "journalctl is limited to -u <unit> -n <1-500> --no-pager" ;;
  docker) docker_ok "${rest[@]}" ||
    refuse "docker is limited to 'ps [-a] [--no-trunc] [--format json]' and 'logs --tail <1-500> [-t] <name>'" ;;
  tail) tail_ok "${rest[@]}" ||
    refuse "tail is limited to -n <1-500> and a fixed list of /var/log files" ;;
  cat) cat_ok "${rest[@]}" ||
    refuse "cat is limited to /etc/os-release-class reads" ;;
  *) refuse "'$prog' is not in the read-only grammar" ;;
esac

run=("$prog" "${rest[@]}")
case $prog in
  journalctl) run=(sudo -n /usr/bin/journalctl "${rest[@]}") ;;
  tail) run=(sudo -n /usr/bin/tail "${rest[@]}") ;;
  docker) run=("$(docker_bin)" "${rest[@]}") ;;
esac

logline "$cmd"
exec "${run[@]}"
