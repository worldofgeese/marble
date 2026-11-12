#!/usr/bin/bash
# Forced command for Marble's SSH key (~/.ssh/authorized_keys.d/marble on
# loving-kypris). It records each command in the host journal, tagged marble,
# and then runs it unchanged, interactive shells included. It limits nothing:
# the factory's shell is unrestricted (Forgejo issue #10, "Host access").
# Read the record with: journalctl -t marble -g "^ssh: "
cmd=${SSH_ORIGINAL_COMMAND-}
if [ -z "$cmd" ]; then
  logger -t marble --size 65536 -- "ssh: interactive shell"
  exec bash -l
fi
logger -t marble --size 65536 -- "ssh: $cmd"
exec bash -c "$cmd"
