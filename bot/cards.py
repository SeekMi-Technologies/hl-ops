"""Card builders — every interactive surface the bot shows, in one place.

Mirrors the app repo's confirm-card pattern (Hidden_Layer_Internal encoder/channels/
feishu.py): buttons carry a small dict that round-trips through the cardAction event;
ours are namespaced `{"fb": ...}` so the two bots' cards can never confuse each other.
A decided card is always REPLACED (buttons removed) before the slow work runs, so a
second tap is impossible.
"""
from __future__ import annotations

import time
from typing import Any

from lark_channel import new_card


def _ago(ts: float) -> str:
    """Compact relative time for the history card. 0 → 'just now' guard via max()."""
    d = max(0, int(time.time() - ts))
    if d < 60:
        return f"{d}s ago"
    if d < 3600:
        return f"{d // 60}m ago"
    if d < 86400:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"

# Ordered provisioning stages, matched against provision.sh/deploy.sh output markers
# (provisioner.py). Key → label shown on the progress card.
STAGES: list[tuple[str, str]] = [
    ("queued", "queued"),
    ("db", "database + role"),
    ("secrets", "docker secrets"),
    ("schema", "schema init"),
    ("deploy", "stack deploy"),
    ("smoke", "health smoke"),
    ("admin", "admin bootstrap"),
]

# Offboarding stages, matched against deprovision.sh output (provisioner.py). The git
# removal runs in the delete flow itself, after the script succeeds.
DELETE_STAGES: list[tuple[str, str]] = [
    ("queued", "queued"),
    ("stack", "stack teardown"),
    ("secrets", "secrets + configs"),
    ("db", "database + role"),
    ("git", "git removal"),
]


def confirm_action(*, title: str, body_md: str, token: str) -> dict[str, Any]:
    """Confirm/Cancel card. `token` identifies the pending request in flows.py."""
    return (
        new_card()
        .header(title=title[:120], template="orange")
        .markdown(body_md)
        .buttons([
            {"label": "Confirm", "style": "primary",
             "action": {"fb": "confirm", "decision": "approve", "token": token}},
            {"label": "Cancel", "style": "danger",
             "action": {"fb": "confirm", "decision": "reject", "token": token}},
        ])
        .build()
        .data
    )


def progress(*, title: str, done: list[str], current: str | None, note: str = "",
             stages: list[tuple[str, str]] = STAGES) -> dict[str, Any]:
    """In-place progress card: ✅ finished stages, ⏳ the current one, ▫️ the rest."""
    lines = []
    for key, label in stages:
        if key in done:
            lines.append(f"✅ {label}")
        elif key == current:
            lines.append(f"⏳ {label} …")
        else:
            lines.append(f"▫️ {label}")
    body = "\n".join(lines)
    if note:
        body += f"\n\n{note}"
    template = "green" if current is None else "blue"
    return (
        new_card()
        .header(title=title[:120], template=template)
        .markdown(body)
        .build()
        .data
    )


def success(*, org: str, domain: str, admin_email: str, image: str,
            duration_s: float | None = None) -> dict[str, Any]:
    console = f"https://{org}.hl.{domain}"
    took = f" · ⏱ {duration_s:g}s" if duration_s is not None else ""
    return (
        new_card()
        .header(title=f"✅ {org} is live", template="green")
        .markdown(
            f"**Console:** {console}\n"
            f"**Admin:** {admin_email} (password DM'd to the requester — rotate after "
            f"first login)\n"
            f"**Image:** `{image}`{took}\n\n"
            f"**Next step for the org:** log into the console and click **Connect Feishu** "
            f"— the link creates/picks their Feishu app and the bot comes online with no "
            f"restart. Then connect Composio/GitHub/Notion the same way."
        )
        .build()
        .data
    )


def failure(*, title: str, stage: str, log_tail: str, token: str | None) -> dict[str, Any]:
    card = (
        new_card()
        .header(title=f"❌ {title}"[:120], template="red")
        .markdown(
            f"Failed at **{stage}**.\n\n```\n{log_tail[-1500:]}\n```\n"
            "provision/deploy are idempotent — the swarm keeps the old task on a failed "
            "rolling update; nothing to roll back."
        )
    )
    if token:
        card = card.buttons([
            {"label": "Retry", "style": "primary",
             "action": {"fb": "confirm", "decision": "approve", "token": token}},
        ])
    return card.build().data


def delete_warning(*, org: str, footprint_md: str) -> dict[str, Any]:
    """Armed-delete warning. Deliberately NO buttons — confirmation must be typed
    (`delete <org> confirm`), so a stray tap can never destroy an org."""
    return (
        new_card()
        .header(title=f"⚠️ Offboard {org} — destructive"[:120], template="red")
        .markdown(
            f"This will permanently remove:\n{footprint_md}\n\n"
            f"Type `delete {org} confirm` within 5 minutes to proceed. "
            "Anything else (or silence) cancels."
        )
        .build()
        .data
    )


def offboarded(*, org: str, removed: list[str], sha: str,
               duration_s: float | None = None) -> dict[str, Any]:
    checklist = "\n".join(f"✅ {item}" for item in removed)
    took = f"\n\n⏱ teardown ran in {duration_s:g}s" if duration_s is not None else ""
    return (
        new_card()
        .header(title=f"🗑️ {org} offboarded"[:120], template="green")
        .markdown(
            f"{checklist}{took}\n\n"
            f"**Manual cleanup reminders:** cancel the org's Stripe subscription · "
            f"retire the org's Feishu app · Langfuse traces for env `{org}` age out via "
            f"retention.\n\n"
            f"Removal commit `{sha}` — `orgs/{org}` stays recoverable from git history."
        )
        .build()
        .data
    )


def _health_mark(healthy: bool | None) -> str:
    return "▫️" if healthy is None else ("✅" if healthy else "❌")


def _degraded(replicas: str) -> bool:
    """'0/1' → True, '1/1' → False; unparseable counts as degraded (worth a look)."""
    running, _, desired = replicas.partition("/")
    try:
        return int(running) < int(desired.split()[0])
    except ValueError:
        return True


def fleet_ls(*, rows: list[Any], shared: list[Any], latest_tag: str | None,
             warnings: list[str]) -> dict[str, Any]:
    """`ls` — one middot-separated line per org (Feishu markdown tables are unreliable
    across clients; upgrade_flow's plan card uses the same line style)."""
    lines = []
    for r in rows:
        if r.tag is None:
            lines.append(f"▫️ `{r.org}` · {r.channel} · not provisioned — `retry {r.org}`")
            continue
        svcs = " · ".join(
            f"{name} {'**' + reps + '**❗' if _degraded(reps) else reps}"
            for name, reps in sorted(r.services.items()))
        line = f"{_health_mark(r.healthy)} `{r.org}` · {r.channel} · `{r.tag}` · {svcs}"
        if r.update_available:
            line += " ⬆️"
        lines.append(line)

    footer = []
    if latest_tag:
        footer.append(f"latest main: `{latest_tag}`")
    if shared:
        footer.append("shared: " + " · ".join(
            f"{s.stack} {s.replicas}" for s in sorted(shared, key=lambda s: s.stack)))
    body = "\n".join(lines) or "no orgs on the fleet"
    if footer:
        body += "\n\n" + "\n".join(footer)
    if warnings:
        body += "\n\n" + "\n".join(f"⚠️ {w}" for w in warnings)

    unhealthy = any(r.healthy is False for r in rows)
    attention = warnings or any(r.update_available or r.tag is None for r in rows)
    template = "red" if unhealthy else ("orange" if attention else "green")
    return (
        new_card()
        .header(title=f"Fleet — {len(rows)} orgs", template=template)
        .markdown(body)
        .build()
        .data
    )


def org_status(*, status: Any, domain: str) -> dict[str, Any]:
    """`status <org>` — detail card built from a fleet_status.OrgStatus."""
    running = [t for t in status.tasks if t.desired == "Running"]
    failed = [t for t in status.tasks if t.error][-5:]

    body = (
        f"**Console:** https://{status.org}.hl.{domain}\n"
        f"**Channel:** {status.channel} · **Image:** `{status.tag or 'not provisioned'}` · "
        f"**Healthz:** {_health_mark(status.healthy)}\n"
    )
    if running:
        body += "\n" + "\n".join(
            f"`{t.name}` · {t.current} · node {t.node or '?'}" for t in running)
    if failed:
        fails = "\n".join(f"{t.name}: {t.error[:200]}" for t in failed)
        body += f"\n\n**Recent failures:**\n```\n{fails}\n```"
    if status.warnings:
        body += "\n\n" + "\n".join(f"⚠️ {w}" for w in status.warnings)

    template = ("orange" if status.healthy is None
                else "green" if status.healthy else "red")
    return (
        new_card()
        .header(title=f"{status.org} — status"[:120], template=template)
        .markdown(body)
        .build()
        .data
    )


def fleet_stats(*, report: Any) -> dict[str, Any]:
    """`stats` — per-node/host/per-stack resources from a fleet_status.StatsReport."""
    sections = []
    if report.per_node:
        node_lines = []
        for n in report.per_node:
            head = (f"`{n.hostname}`{' ⭐' if n.is_self else ''} · {n.role} · "
                    f"{n.state}/{n.availability}")
            if n.manager_status:
                head += f" · {n.manager_status}"
            node_lines.append(head)
            node_lines.append(
                f"   {n.cpus:g} cpu · {n.mem_h} · {n.tasks} tasks · "
                f"live {n.live or n.live_note or '—'}")
        sections.append("**Nodes**\n" + "\n".join(node_lines))
    sections.append(f"**Host**\n{report.load}\n{report.memory}\n{report.disk}")
    if report.per_stack:
        sections.append("**Per stack**\n" + "\n".join(
            f"`{stack}` · {usage}" for stack, usage in report.per_stack))
    if report.docker_df:
        sections.append(f"**Docker disk**\n{report.docker_df}")
    body = "\n\n".join(sections)
    if report.warnings:
        body += "\n\n" + "\n".join(f"⚠️ {w}" for w in report.warnings)
    return (
        new_card()
        .header(title="Fleet stats", template="orange" if report.warnings else "green")
        .markdown(body)
        .build()
        .data
    )


def org_logs(*, org: str, service: str, lines: int, report: Any) -> dict[str, Any]:
    """`logs <org>` — recent task events (why it died) above the log tail."""
    body = ""
    if report.events:
        body += "**Recent task events**\n" + "\n".join(report.events) + "\n\n"
    body += f"```\n{report.tail}\n```"
    if report.warnings:
        body += "\n\n" + "\n".join(f"⚠️ {w}" for w in report.warnings)
    return (
        new_card()
        .header(title=f"{org}_{service} — last {lines} lines"[:120], template="blue")
        .markdown(body)
        .build()
        .data
    )


def op_history(*, records: list[Any], org: str | None = None) -> dict[str, Any]:
    """`history` — recent fleet operations with durations, newest first."""
    scope = f" — `{org}`" if org else ""
    if not records:
        body = f"No recorded operations yet{scope}."
    else:
        lines = [
            f"{'✅' if r.ok else '❌'} `{r.kind}` `{r.org}` · {r.duration_s:g}s · "
            f"{_ago(r.ts_epoch)}" for r in records
        ]
        body = "\n".join(lines)
        top = records[0]
        if top.stages:
            body += (f"\n\n**Latest stage breakdown** (`{top.kind} {top.org}`)\n"
                     + " · ".join(f"{s} {d:g}s" for s, d in top.stages))
    return (
        new_card()
        .header(title=f"Op history{scope}"[:120], template="blue")
        .markdown(body)
        .build()
        .data
    )


def decided(*, title: str, approved: bool, status: str) -> dict[str, Any]:
    """Replace a confirm card the instant it is decided (buttons gone)."""
    mark = "✅ Confirmed" if approved else "❌ Cancelled"
    return (
        new_card()
        .header(title=f"{mark} — {title}"[:120],
                template="green" if approved else "red")
        .markdown(status)
        .build()
        .data
    )
