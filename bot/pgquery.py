"""Read-only queries against an org's own database, via the bot's PG admin URL.

Uses psql (already in the image for provision.sh) with values passed as psql variables
and quoted by psql itself (:'name'), never formatted into the SQL. Variables are only
interpolated in SQL read from a script, so the query goes in on stdin, not -c.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from .config import Config


class PgQueryError(Exception):
    pass


def _org_url(admin_url: str, org: str) -> str:
    # Same swap provision.sh does: ${PG_ADMIN_URL%/*}/hl_<org>
    return f"{admin_url.rsplit('/', 1)[0]}/hl_{org}"


async def scalar(cfg: Config, org: str, sql: str, **variables: str) -> str:
    """First column of the first row ('' for no row / NULL)."""
    args = ["psql", _org_url(cfg.pg_admin_url, org), "-X", "-q", "-A", "-t",
            "-v", "ON_ERROR_STOP=1"]
    for name, value in variables.items():
        args += ["-v", f"{name}={value}"]
    proc = await asyncio.create_subprocess_exec(
        *args, "-f", "-",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(sql.encode()), timeout=20)
    except asyncio.TimeoutError as exc:
        proc.kill()
        raise PgQueryError(f"{org}: query timed out") from exc
    if proc.returncode != 0:
        raise PgQueryError(f"{org}: {err.decode().strip()[-300:]}")
    return out.decode().strip().splitlines()[0].strip() if out.strip() else ""


OWNER_SQL = """
SELECT 1 FROM person
 WHERE lower(email) = lower(:'email') AND role = 'owner' AND status = 'active'
   AND login_enabled_at IS NOT NULL
 LIMIT 1;
"""

# usage_events_local gets a row for every billed model call — commander turns,
# background tasks, memory — so its newest row is the org's last real activity.
LAST_ACTIVITY_SQL = "SELECT extract(epoch FROM max(ts)) FROM usage_events_local;"


async def owner_exists(cfg: Config, org: str, email: str) -> bool:
    """True when the org has a sign-in-able owner with this email — what the welcome
    email promises. provision.sh swallows an add-admin failure, so /readyz alone does
    not prove it."""
    return await scalar(cfg, org, OWNER_SQL, email=email) == "1"


async def last_activity(cfg: Config, org: str) -> datetime | None:
    value = await scalar(cfg, org, LAST_ACTIVITY_SQL)
    return datetime.fromtimestamp(float(value), tz=timezone.utc) if value else None
