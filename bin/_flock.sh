#!/usr/bin/env bash
# Sourced helper — one mutex for EVERY fleet-mutating op, whichever runner owns it.
#
# The fleet bot serializes ops with an in-process asyncio exec_lock (bot/state.py), which
# nothing outside its container can observe — a CI/SSH path running the same scripts on
# the host bypasses it entirely (e.g. a `deprovision` workflow racing a bot upgrade).
# This file lock lives on /opt/hl-fleet, the host bind that exists on the manager AND
# inside the fleetbot container, so the same inode serializes both worlds. The runners
# are different users — the bot is root, CD/CI ssh in as `deploy` (uid 1001) — so the
# file is 0666: whoever creates it must leave it openable by the other. /opt/hl-fleet is
# root-owned, so `deploy` cannot create it; rollout pre-creates it once:
#   install -m 666 /dev/null /opt/hl-fleet/.fleet-op.lock
#
#   source "$HERE/bin/_flock.sh"        # right after `set -euo pipefail`
#
# fd 200 is inherited by child processes, so a script that shells out to another
# (provision.sh → deploy.sh → db-backup.sh) holds one lock for the whole run — nested
# scripts see HL_FLEET_LOCK_HELD and skip re-locking. The flip side: anything started in
# the BACKGROUND keeps the lock until it exits. Detach such a child with `200>&-`.
#
# Tunables: HL_FLEET_LOCK_DIR (default /opt/hl-fleet), HL_FLEET_LOCK_WAIT (default 900s —
# a deploy can hold the lock through a full roll + readyz window). If the lock file
# cannot be opened we WARN loudly and run unlocked rather than breaking every runner.
if [[ -z "${HL_FLEET_LOCK_HELD:-}" ]]; then
  _hl_lock="${HL_FLEET_LOCK_DIR:-/opt/hl-fleet}/.fleet-op.lock"
  # Probe in a subshell: a failed redirect on a bare `exec` would also take the 2>/dev/null
  # with it for the rest of the script.
  if ( : >>"$_hl_lock" ) 2>/dev/null; then
    exec 200>>"$_hl_lock"
    chmod 666 "$_hl_lock" 2>/dev/null || true
    if flock --wait "${HL_FLEET_LOCK_WAIT:-900}" 200; then
      export HL_FLEET_LOCK_HELD=1
    else
      echo "another fleet op still holds $_hl_lock after ${HL_FLEET_LOCK_WAIT:-900}s" >&2
      exit 1
    fi
  else
    _hl_msg="cannot open $_hl_lock — running WITHOUT the fleet op mutex"
    if [[ -n "${GITHUB_ACTIONS:-}" ]]; then echo "::warning::$_hl_msg"; fi
    echo "WARN: $_hl_msg" >&2
  fi
fi
