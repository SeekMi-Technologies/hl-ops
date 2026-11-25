"""Read-only fleet observability — data gathering for ls / status / stats / logs.

No exec_lock, no busy_orgs, no confirm cards: pure reads, safe to run concurrently
and even while a deploy holds the mutation lock. Every data source degrades
independently — a failed source becomes a warning line on the card, never a crash.
The only fatal case is `docker service ls` itself failing (nothing to render).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops, images
from .config import Config

log = logging.getLogger("fleetbot.status")

# Services every org stack runs. Latest main runs ONE service — `hl run` (watcher/notion
# were dropped after 071b1e8; see bin/render.py). Kept as a tuple so `logs` can validate
# a service arg and so a future extra service is a one-line change.
ORG_SERVICES = ("core",)

LOGS_MAX_LINES = 200
LOGS_MAX_CHARS = 3500  # keeps a log card to a couple of message sections


class FleetStatusError(Exception):
    """docker CLI failed or timed out — message is safe to show operators."""


# --------------------------------------------------------------------- models


@dataclass(frozen=True)
class ServiceInfo:
    """One line of `docker service ls`."""

    stack: str      # "acme" for "acme_core"; the full name when there is no "_"
    service: str    # "core", or "" for a standalone shared service (traefik/embedder)
    replicas: str   # "1/1"
    image: str      # full ref

    @property
    def tag(self) -> str:
        _, _, tag = self.image.rpartition(":")
        return tag


@dataclass(frozen=True)
class TaskInfo:
    """One line of `docker stack ps <org>`."""

    name: str          # "acme_core.1"
    image: str
    node: str
    desired: str       # "Running" | "Shutdown"
    current: str       # "Running 3 hours ago" | "Failed 2 minutes ago"
    error: str


@dataclass
class OrgRow:
    """One row of the `ls` card."""

    org: str
    channel: str                        # "main" | "org"
    tag: str | None                     # None = not provisioned
    services: dict[str, str] = field(default_factory=dict)  # {"core": "1/1", ...}
    healthy: bool | None = None         # None = not probed (unprovisioned)
    update_available: bool | None = None  # None = unknown (GHCR check failed / org channel)


@dataclass
class OrgStatus:
    org: str
    channel: str
    tag: str | None
    healthy: bool | None
    tasks: list[TaskInfo] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class NodeStat:
    """One swarm node: capacity + placement (from the manager) + optional live usage."""
    hostname: str
    role: str            # "manager" | "worker"
    state: str           # "ready" | "down"
    availability: str    # "active" | "drain" | "pause"
    manager_status: str  # "Leader" | "Reachable" | "" (workers)
    addr: str            # node advertise addr (used for the optional ssh live pull)
    cpus: float          # capacity, cores (NanoCPUs / 1e9)
    mem_h: str           # capacity, human ("15.6GiB")
    engine: str          # docker engine version
    tasks: int           # running tasks placed here (the "what runs on this worker")
    is_self: bool        # the node the bot runs on (manager) — live via local socket
    live: str | None = None   # "cpu X% · mem Y" or None when not collected
    live_note: str = ""       # why live is missing ("remote stats off", "unreachable")


@dataclass
class StatsReport:
    per_node: list[NodeStat] = field(default_factory=list)
    load: str = "?"
    memory: str = "?"
    disk: str = "?"
    per_stack: list[tuple[str, str]] = field(default_factory=list)  # (stack, "cpu … · mem …")
    docker_df: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass
class LogsReport:
    """`logs <org>` result: recent task lifecycle events + the log tail.

    The events come from `docker stack ps` (desired/current state + Error) — this is
    where a kill shows up (exit 137 / OOM), which the log tail alone can miss once the
    swarm has replaced the dead task.
    """
    events: list[str] = field(default_factory=list)
    tail: str = ""
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- CLI runners


async def _docker(*args: str, timeout: float = 10.0, merge_stderr: bool = False) -> str:
    """Run one docker command and return its output. FleetStatusError on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        raise FleetStatusError(f"docker {args[0]} timed out after {timeout:.0f}s") from None
    except OSError as exc:
        raise FleetStatusError(f"docker unavailable: {exc}") from exc
    if proc.returncode != 0:
        detail = err.decode(errors="replace")[-300:] if err is not None else f"exit {proc.returncode}"
        raise FleetStatusError(
            f"docker {' '.join(args[:2])} failed: {detail}")
    return out.decode(errors="replace")


async def _docker_json(*args: str, timeout: float = 10.0) -> list[dict]:
    """docker … --format '{{json .}}' → list of dicts (bad lines skipped, not fatal)."""
    text = await _docker(*args, "--format", "{{json .}}", timeout=timeout)
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            log.warning("unparseable docker json line skipped: %r", line[:120])
    return rows


# -------------------------------------------------------------- pure parsers


def parse_service_ls(rows: list[dict]) -> list[ServiceInfo]:
    out = []
    for r in rows:
        name = r.get("Name", "")
        stack, sep, service = name.partition("_")
        out.append(ServiceInfo(
            stack=stack if sep else name,
            service=service,
            replicas=r.get("Replicas", "?"),
            image=r.get("Image", ""),
        ))
    return out


def parse_stack_ps(rows: list[dict]) -> list[TaskInfo]:
    return [TaskInfo(
        name=r.get("Name", ""),
        image=r.get("Image", ""),
        node=r.get("Node", ""),
        desired=r.get("DesiredState", ""),
        current=r.get("CurrentState", ""),
        error=r.get("Error", ""),
    ) for r in rows]


def parse_node_inspect(insp: dict, *, tasks: int, is_self: bool) -> NodeStat:
    """`docker node inspect` dict → NodeStat (capacity + role + addr)."""
    desc = insp.get("Description", {})
    res = desc.get("Resources", {})
    spec = insp.get("Spec", {})
    status = insp.get("Status", {})
    mgr = insp.get("ManagerStatus") or {}
    manager_status = ("Leader" if mgr.get("Leader")
                      else str(mgr.get("Reachability", "")).capitalize() if mgr else "")
    return NodeStat(
        hostname=desc.get("Hostname", "?"),
        role=spec.get("Role", "?"),
        state=status.get("State", "?"),
        availability=spec.get("Availability", "?"),
        manager_status=manager_status,
        addr=status.get("Addr", ""),  # worker advertise addr — the ssh target
        cpus=res.get("NanoCPUs", 0) / 1e9,
        mem_h=_human_bytes(res.get("MemoryBytes", 0)),
        engine=desc.get("Engine", {}).get("EngineVersion", "?"),
        tasks=tasks,
        is_self=is_self,
    )


def task_events(tasks: list[TaskInfo], org: str, service: str, limit: int = 6) -> list[str]:
    """Recent lifecycle events for one org service, in docker's order (newest first).

    A running task renders ✅; a shut-down/failed one renders ⚠️ with its Error
    (exit code / OOM) — the "why did it die" that the log tail omits once the swarm
    has replaced the dead task.
    """
    want = f"{org}_{service}"
    events: list[str] = []
    for t in tasks:
        if t.name.split(".", 1)[0] != want:  # "acme_core.1[.<id>]" → "acme_core"
            continue
        ok = t.desired == "Running" and not t.error
        parts = [t.current or t.desired or "?"]
        if t.node:
            parts.append(f"node {t.node}")
        if t.error:
            parts.append(t.error)
        events.append(("✅ " if ok else "⚠️ ") + " · ".join(parts))
        if len(events) >= limit:
            break
    return events


def _mem_to_bytes(s: str) -> float:
    """'512.4MiB' → bytes. Unknown unit → 0."""
    units = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40,
             "kB": 1e3, "MB": 1e6, "GB": 1e9}
    s = s.strip()
    for unit in sorted(units, key=len, reverse=True):
        if s.endswith(unit):
            try:
                return float(s[: -len(unit)]) * units[unit]
            except ValueError:
                return 0.0
    return 0.0


def _human_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f}{unit}" if unit in ("B", "KiB") else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TiB"


def _cpu_perc(row: dict) -> float:
    try:
        return float(row.get("CPUPerc", "0%").rstrip("%"))
    except ValueError:
        return 0.0


def _mem_used_limit(row: dict) -> tuple[float, float]:
    """`docker stats` MemUsage 'used / limit' → (used_bytes, limit_bytes)."""
    used, _, limit = row.get("MemUsage", "0B / 0B").partition("/")
    return _mem_to_bytes(used), _mem_to_bytes(limit)


def _sum_live(rows: list[dict]) -> str:
    """Sum a set of `docker stats` rows → 'cpu X% · mem used [/ limit]'."""
    cpu = used = limit = 0.0
    for r in rows:
        cpu += _cpu_perc(r)
        u, l = _mem_used_limit(r)
        used += u
        limit += l
    tail = f" / {_human_bytes(limit)}" if limit else ""
    return f"cpu {cpu:.1f}% · mem {_human_bytes(used)}{tail}"


def group_stats_by_stack(rows: list[dict]) -> list[tuple[str, str]]:
    """`docker stats` rows → [(stack, 'cpu X% · mem used / limit')] sorted by name.

    Task containers are named `<stack>_<service>.<slot>.<taskid>`; standalone
    containers group under their own name. The memory limit (right of the `/`) is
    the swarm reservation/limit — previously discarded, now shown so an org nearing
    its cap is visible.
    """
    groups: dict[str, list[dict]] = {}
    for r in rows:
        name = r.get("Name", "")
        stack = name.partition("_")[0] if "_" in name.split(".", 1)[0] else name.split(".", 1)[0]
        groups.setdefault(stack, []).append(r)
    return [(stack, _sum_live(rs)) for stack, rs in sorted(groups.items())]


# ------------------------------------------------------------- docker sources


async def service_ls() -> list[ServiceInfo]:
    return parse_service_ls(await _docker_json("service", "ls"))


async def stack_ps(org: str) -> list[TaskInfo]:
    return parse_stack_ps(await _docker_json("stack", "ps", org, "--no-trunc"))


async def node_ls() -> list[dict]:
    return await _docker_json("node", "ls")


async def local_node_id() -> str:
    """The node the bot runs on (the manager) — its live stats come from the local socket."""
    return (await _docker("info", "--format", "{{.Swarm.NodeID}}")).strip()


async def node_inspect(node_id: str) -> dict:
    rows = await _docker_json("node", "inspect", node_id)
    return rows[0] if rows else {}


async def node_ps_count(node_id: str) -> int:
    """Desired-running tasks placed on a node — the 'what runs on this worker' count.
    Reads from the manager (no ssh); works for every node."""
    rows = await _docker_json(
        "node", "ps", node_id, "--filter", "desired-state=running", "--no-trunc")
    return len(rows)


async def container_stats() -> list[dict]:
    # `docker stats` samples for ~2s even with --no-stream; give it room.
    return await _docker_json("stats", "--no-stream", timeout=20.0)


async def remote_container_stats(cfg: Config, addr: str, timeout: float = 15.0) -> list[dict]:
    """`docker stats` on a worker over SSH (opt-in). FleetStatusError on any failure.

    Direct `ssh -i <key> … docker stats` (not docker-over-ssh) for full control of the
    key + host-key policy. TOFU-pins the worker in a persistent known_hosts on the volume.
    """
    # The remote command MUST be one string: ssh joins trailing argv with spaces and the
    # WORKER's shell re-splits the result, which shredded the unquoted `{{json .}}` format
    # (the space inside it split into `{{json` + `.}}`, so docker saw `.}}` as a container
    # → nonzero exit → every worker read as "unreachable"). Single-quote it so the remote
    # shell keeps the format intact.
    remote_cmd = "docker stats --no-stream --format '{{json .}}'"
    argv = [
        "ssh", "-i", str(cfg.node_ssh_key_path),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={cfg.node_known_hosts_path}",
        f"{cfg.node_ssh_user}@{addr}",
        remote_cmd,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        raise FleetStatusError(f"ssh {addr} timed out after {timeout:.0f}s") from None
    except OSError as exc:
        raise FleetStatusError(f"ssh unavailable: {exc}") from exc
    if proc.returncode != 0:
        raise FleetStatusError(f"ssh {addr} failed: {err.decode(errors='replace')[-200:]}")
    rows: list[dict] = []
    for line in out.decode(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return rows


async def system_df() -> list[dict]:
    # `docker system df` scans every image layer — slow on a manager with a big cache
    # (30s+ seen in prod). Give it room; a miss degrades quietly (see gather_stats).
    return await _docker_json("system", "df", timeout=35.0)


async def service_logs(org: str, service: str, lines: int) -> str:
    # --timestamps so a line can be placed relative to a kill; --raw drops the
    # task-name prefix (the task events block already carries task identity).
    # Docker forwards container stderr to CLI stderr. Merge it at the pipe so
    # the timeline includes both streams in the order Docker emitted them.
    return await _docker(
        "service", "logs", "--timestamps", "--tail", str(lines), "--raw",
        f"{org}_{service}", timeout=15.0, merge_stderr=True)


# ------------------------------------------------------------------- readyz


async def readyz_ok(console_url: str, timeout: float = 10.0) -> bool:
    """Probe operational Postgres readiness at an org's console URL (gitops.org_url).
    Never raises — any failure is False.

    10 s, not 5: this probe crosses Cloudflare → Traefik on the manager → the overlay over
    Tailscale to a Contabo worker → the core → shared Postgres back on the manager. acme
    answered 200 in 9.6 s and read as "not ready" in ls/status (hl-ops #162)."""

    def probe() -> bool:
        try:
            # Cloudflare fronts the consoles and 403s the default Python-urllib
            # User-Agent (bot protection) — send our own, like curl does.
            req = urllib.request.Request(
                f"{console_url}/readyz",
                headers={"User-Agent": "hl-fleetbot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    return await asyncio.get_running_loop().run_in_executor(None, probe)


async def readyz_many(repo_dir: Path, orgs: list[str]) -> dict[str, bool]:
    """Concurrent probes — wall time ≈ one probe timeout regardless of org count."""
    results = await asyncio.gather(
        *(readyz_ok(gitops.org_url(repo_dir, org)) for org in orgs))
    return dict(zip(orgs, results))


# --------------------------------------------------------------- host readers
# The bot container shares the host kernel; /proc/loadavg and /proc/meminfo report
# HOST-wide values (plain docker, no lxcfs), which is exactly what `stats` wants.


def host_load() -> str:
    parts = open("/proc/loadavg").read().split()
    return f"load {parts[0]} / {parts[1]} / {parts[2]} (1/5/15m)"


def host_memory() -> str:
    fields = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            key, _, rest = line.partition(":")
            fields[key] = int(rest.split()[0]) * 1024  # kB → bytes
    total, avail = fields["MemTotal"], fields["MemAvailable"]
    return f"mem {_human_bytes(total - avail)} used / {_human_bytes(total)}"


def disk_root() -> str:
    st = os.statvfs("/")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return f"disk {_human_bytes(total - free)} used / {_human_bytes(total)}"


# --------------------------------------------------------- gather entrypoints


async def gather_ls(cfg: Config) -> tuple[list[OrgRow], list[ServiceInfo], str | None, list[str]]:
    """(org rows, shared/non-org services, latest main tag, warnings).

    Raises FleetStatusError only if `docker service ls` itself fails.
    """
    if cfg.dry_run:
        return _fake_ls()
    # Local read only — no ssh refresh() here: mutating flows keep the clone fresh,
    # and a read command must stay fast and side-effect free.
    orgs = gitops.list_orgs(cfg.repo_dir)
    warnings: list[str] = []

    services_res, health, latest_res = await asyncio.gather(
        service_ls(),
        readyz_many(cfg.repo_dir, orgs),
        _latest_main_tag_safe(cfg),
        return_exceptions=True,
    )
    if isinstance(services_res, BaseException):
        raise services_res if isinstance(services_res, FleetStatusError) \
            else FleetStatusError(str(services_res))
    if isinstance(health, BaseException):  # readyz_many never raises, but belt-and-braces
        warnings.append(f"readyz probes failed: {health}")
        health = {}
    latest_tag, latest_warning = latest_res if not isinstance(latest_res, BaseException) \
        else (None, str(latest_res))
    if latest_warning:
        warnings.append(latest_warning)

    by_stack: dict[str, list[ServiceInfo]] = {}
    for svc in services_res:
        by_stack.setdefault(svc.stack, []).append(svc)

    rows: list[OrgRow] = []
    for org in orgs:
        channel = gitops.image_channel(cfg.repo_dir, org)
        stack_services = by_stack.pop(org, [])
        core = next((s for s in stack_services if s.service == "core"), None)
        row = OrgRow(org=org, channel=channel, tag=core.tag if core else None)
        if core is None:
            rows.append(row)  # in git, no stack → not provisioned
            continue
        row.services = {s.service: s.replicas for s in stack_services}
        row.healthy = health.get(org)
        if channel == "main" and latest_tag is not None:
            row.update_available = row.tag != latest_tag
        rows.append(row)

    shared = [s for lst in by_stack.values() for s in lst]
    return rows, shared, latest_tag, warnings


async def _latest_main_tag_safe(cfg: Config) -> tuple[str | None, str | None]:
    """(short tag, warning) — GHCR failure degrades to a warning, never a crash."""
    try:
        ref = await asyncio.wait_for(images.latest_main_tag(cfg), timeout=10)
        return ref.rpartition(":")[2], None
    except Exception as exc:
        return None, f"update check skipped (GHCR: {exc})"


async def gather_status(cfg: Config, org: str) -> OrgStatus | None:
    """Full per-org detail; None = unknown org. Raises FleetStatusError on docker failure."""
    if cfg.dry_run:
        return _fake_status(org)
    known = org in gitops.list_orgs(cfg.repo_dir)
    tag_ref, tasks, healthy = await asyncio.gather(
        images.current_image(org),
        _stack_ps_safe(org),
        readyz_ok(gitops.org_url(cfg.repo_dir, org)),
    )
    if not known and tag_ref is None:
        return None
    status = OrgStatus(
        org=org,
        channel=gitops.image_channel(cfg.repo_dir, org) if known else "?",
        tag=tag_ref.rpartition(":")[2] if tag_ref else None,
        healthy=healthy if tag_ref else None,
    )
    if isinstance(tasks, str):
        status.warnings.append(tasks)
    else:
        status.tasks = tasks
    if not known:
        status.warnings.append("org has a running stack but no orgs/ dir in git")
    return status


async def _stack_ps_safe(org: str) -> list[TaskInfo] | str:
    try:
        return await stack_ps(org)
    except FleetStatusError as exc:
        return f"task list unavailable: {exc}"


async def _local_node_id_safe() -> str:
    try:
        return await local_node_id()
    except FleetStatusError:
        return ""


async def _gather_nodes(cfg: Config, node_rows: list[dict], self_id: str,
                        local_stats: list[dict]) -> tuple[list[NodeStat], list[dict]]:
    """(per-node stats, all container-stats rows across every node).

    Capacity + placement come from the manager; live usage from the local socket (self)
    or the opt-in ssh pull (workers). Each node degrades independently: a failed
    inspect/ssh becomes a note on that node, never a crash. The raw per-node rows are
    also returned so `per_stack` can aggregate fleet-wide (an org core on a worker would
    otherwise be invisible — manager-local `docker stats` can't see it)."""
    async def build(nl: dict) -> tuple[NodeStat, list[dict]]:
        node_id = str(nl.get("ID", "")).strip().rstrip("*")
        is_self = bool(self_id) and (node_id == self_id
                                     or self_id.startswith(node_id)
                                     or node_id.startswith(self_id))
        try:
            insp = await node_inspect(node_id)
        except FleetStatusError:
            insp = {}
        try:
            tasks = await node_ps_count(node_id)
        except FleetStatusError:
            tasks = 0
        ns = parse_node_inspect(insp, tasks=tasks, is_self=is_self)
        if ns.hostname == "?":  # inspect failed → fall back to the node ls row
            ns.hostname = nl.get("Hostname", "?")
        rows: list[dict] = []
        if is_self:
            rows = local_stats
            ns.live = _sum_live(rows)
        elif not cfg.remote_stats_enabled:
            ns.live_note = "remote stats off"
        elif not ns.addr:
            ns.live_note = "no addr"
        else:
            try:
                rows = await remote_container_stats(cfg, ns.addr)
                ns.live = _sum_live(rows)
            except FleetStatusError:
                ns.live_note = "unreachable"
        return ns, rows

    results = await asyncio.gather(*(build(nl) for nl in node_rows))
    per_node = [ns for ns, _ in results]
    all_rows = [row for _, rows in results for row in rows]
    return per_node, all_rows


async def gather_stats(cfg: Config) -> StatsReport:
    """Per-node (capacity + placement + live) + host + per-stack report. Every source
    degrades independently."""
    if cfg.dry_run:
        return _fake_stats()
    report = StatsReport()

    nodes_res, self_res, local_stats_res, df_res = await asyncio.gather(
        node_ls(), _local_node_id_safe(), container_stats(), system_df(),
        return_exceptions=True)

    node_rows = [] if isinstance(nodes_res, BaseException) else nodes_res
    if isinstance(nodes_res, BaseException):
        report.warnings.append(f"node list unavailable: {nodes_res}")
    self_id = "" if isinstance(self_res, BaseException) else self_res

    if isinstance(local_stats_res, BaseException):
        report.warnings.append(f"container stats unavailable: {local_stats_res}")
        local_stats: list[dict] = []
    else:
        local_stats = local_stats_res

    # per_stack aggregates every node's rows (manager local + each worker's ssh pull),
    # so an org core running on a worker shows up — not just the manager's containers.
    report.per_node, all_rows = await _gather_nodes(cfg, node_rows, self_id, local_stats)
    report.per_stack = group_stats_by_stack(all_rows)

    # Multi-node fleet without the ssh key: workers show capacity + placement but no live
    # cpu/mem (docker stats is manager-local). Say it once, not once per worker.
    if len(node_rows) > 1 and not cfg.remote_stats_enabled:
        report.warnings.append(
            "worker live cpu/mem needs the node ssh key (README §G) — "
            "showing manager-local live stats only")

    if isinstance(df_res, BaseException):
        # Non-critical (host disk is already shown above) and the slowest source — a miss
        # just drops the line, no scary warning cluttering the card. Logged for operators.
        log.warning("docker system df unavailable: %s", df_res)
    else:
        report.docker_df = " · ".join(
            f"{r.get('Type', '?')} {r.get('Size', '?')} ({r.get('Reclaimable', '?')} reclaimable)"
            for r in df_res)

    for attr, reader in (("load", host_load), ("memory", host_memory), ("disk", disk_root)):
        try:
            setattr(report, attr, reader())
        except Exception as exc:
            report.warnings.append(f"host {attr} unavailable: {exc}")
    return report


async def gather_logs(cfg: Config, org: str, service: str, lines: int) -> LogsReport:
    """Recent task events + the (timestamped) log tail, truncated to card-safe size."""
    if cfg.dry_run:
        return _fake_logs(org, service, lines)
    report = LogsReport()
    # Task events first, and safely: this is where a kill is explained, and it still
    # works when the service currently has no running task to stream logs from.
    tasks = await _stack_ps_safe(org)
    if isinstance(tasks, str):
        report.warnings.append(tasks)
    else:
        report.events = task_events(tasks, org, service)
    # service_logs may raise (unknown org) — let it propagate to the caller's handler.
    text = (await service_logs(org, service, min(lines, LOGS_MAX_LINES))).strip()
    text = text or "(no log output)"
    if len(text) > LOGS_MAX_CHARS:
        text = "…" + text[-LOGS_MAX_CHARS:]
    report.tail = text
    return report


# ------------------------------------------------------------- dry-run fakes
# Canned data covers every render branch so FLEETBOT_DRY_RUN=1 rehearsal exercises
# the full card pipeline: healthy-on-latest, unhealthy+update+failed task,
# unprovisioned, and an org-channel org.


def _fake_ls() -> tuple[list[OrgRow], list[ServiceInfo], str | None, list[str]]:
    latest = "main-ab12cd3"
    rows = [
        OrgRow(org="acme", channel="main", tag=latest,
               services={"core": "1/1"},
               healthy=True, update_available=False),
        OrgRow(org="gingiris", channel="main", tag="main-90ef123",
               services={"core": "0/1"},
               healthy=False, update_available=True),
        OrgRow(org="iris", channel="org", tag="iris-77aa88b",
               services={"core": "1/1"},
               healthy=True, update_available=None),
        OrgRow(org="newco", channel="main", tag=None),
    ]
    shared = [
        ServiceInfo(stack="traefik", service="traefik", replicas="1/1", image="traefik:v3"),
        ServiceInfo(stack="fleetbot", service="bot", replicas="1/1", image="fleetbot:1"),
        ServiceInfo(stack="embedder", service="", replicas="1/1", image="embedder:1"),
    ]
    return rows, shared, latest, ["dry-run: canned data"]


def _fake_status(org: str) -> OrgStatus:
    return OrgStatus(
        org=org, channel="main", tag="main-ab12cd3", healthy=False,
        tasks=[
            TaskInfo(name=f"{org}_core.1", image="hl:main-ab12cd3", node="manager",
                     desired="Running", current="Running 3 hours ago", error=""),
            TaskInfo(name=f"{org}_core.1", image="hl:main-90ef123", node="manager",
                     desired="Shutdown", current="Failed 4 hours ago",
                     error='task: non-zero exit (137): "OOM killed"'),
        ],
        warnings=["dry-run: canned data"],
    )


def _fake_stats() -> StatsReport:
    return StatsReport(
        per_node=[
            NodeStat(hostname="hl-manager", role="manager", state="ready",
                     availability="active", manager_status="Leader", addr="100.64.0.1",
                     cpus=4.0, mem_h="15.6GiB", engine="27.5.1", tasks=6, is_self=True,
                     live="cpu 4.7% · mem 1.9GiB / 4.1GiB"),
            NodeStat(hostname="hl-worker-1", role="worker", state="ready",
                     availability="active", manager_status="", addr="100.64.0.2",
                     cpus=2.0, mem_h="7.8GiB", engine="27.5.1", tasks=2, is_self=False,
                     live_note="remote stats off"),
        ],
        load="load 0.42 / 0.38 / 0.35 (1/5/15m)",
        memory="mem 5.2GiB used / 15.6GiB",
        disk="disk 41.0GiB used / 97.9GiB",
        per_stack=[("acme", "cpu 3.2% · mem 512MiB / 700MiB"),
                   ("embedder", "cpu 0.4% · mem 890MiB / 2GiB"),
                   ("gingiris", "cpu 1.1% · mem 498MiB / 700MiB")],
        docker_df="Images 12.4GB (3.1GB reclaimable) · Containers 1.2GB (0B reclaimable)",
        warnings=["dry-run: canned data"],
    )


def _fake_logs(org: str, service: str, lines: int) -> LogsReport:
    return LogsReport(
        events=[
            "✅ Running 3 hours ago · node hl-manager",
            '⚠️ Failed 4 hours ago · node hl-manager · '
            'task: non-zero exit (137): "OOM killed"',
        ],
        tail=f"[dry-run] would tail {lines} timestamped lines of {org}_{service}",
        warnings=["dry-run: canned data"],
    )
