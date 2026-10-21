#!/usr/bin/env bash
# Sourced helper — one mutex for EVERY fleet-mutating op, whichever runner owns it.
#
# The fleet bot serializes ops with an in-process asyncio exec_lock (bot/state.py), which
# nothing outside its container can observe — a CI/SSH path running the same scripts on
# the host bypasses it entirely (e.g. a `deprovision` workflow racing a bot upgrade).
# This file lock lives on /opt/hl-fleet, the host bind that exists on the manager AND
# inside the fleetbot container, so the same inode serializes both worlds.
#
#   source "$HERE/bin/_flock.sh"        # right after `set -euo pipefail`
#
# fd 200 is inherited by child processes, so a script that shells out to another
# (deploy.sh → db-backup.sh/embedder.sh) holds one lock for the whole run — nested
# scripts see HL_FLEET_LOCK_HELD and skip re-locking.
#
# Tunables: HL_FLEET_LOCK_DIR (default /opt/hl-fleet), HL_FLEET_LOCK_WAIT (default 900s —
# a deploy can hold the lock through a full roll + readyz window). If the lock file is
# not writable we WARN and run unlocked rather than breaking every runner — the
# operator-side fix is `chmod 666 /opt/hl-fleet/.fleet-op.lock` on the manager.
if [[ -z "${HL_FLEET_LOCK_HELD:-}" ]]; then
  _hl_lock="${HL_FLEET_LOCK_DIR:-/opt/hl-fleet}/.fleet-op.lock"
  if ( : > "$_hl_lock" ) 2>/dev/null; then
    exec 200>"$_hl_lock"
    chmod 666 "$_hl_lock" 2>/dev/null || true   # keep it openable by the other runner's uid
    if flock --wait "${HL_FLEET_LOCK_WAIT:-900}" 200; then
      export HL_FLEET_LOCK_HELD=1
    else
      echo "another fleet op still holds the lock after ${HL_FLEET_LOCK_WAIT:-900}s" >&2
      exit 1
    fi
  else
    echo "WARN: cannot open $_hl_lock — running WITHOUT the fleet op mutex" >&2
  fi
fi
