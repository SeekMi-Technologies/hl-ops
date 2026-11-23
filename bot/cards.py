"""Card builders — every interactive surface the bot shows, in one place.

A card is a chat-platform-neutral dict: a title, a tone (blue/green/orange/red/grey) and
a list of elements (markdown, code, table, note, buttons). Flows ask for a confirm, a
progress update, a report, a warning or an outcome here; bot/slack_render.py is the only
place that knows Block Kit. Text is written in one small dialect — `**bold**`,
`` `code` ``, fenced blocks, backslash escapes, `mention()` — which the renderer
translates and escapes.

Buttons carry a small dict that round-trips through the tap event, namespaced
`{"fb": ...}`. A decided card is always REPLACED (buttons removed) before the slow work
runs, so a second tap is impossible.
"""
from __future__ import annotations

import time
from typing import Any

# Wraps a user id in a mention. A control character no customer text survives with
# (md_escape/plain drop them), so only the bot can author a mention.
MENTION_MARK = "\x1f"
LINK_MARK = "\x1e"   # same idea for links: only a URL the bot marks becomes clickable
_FENCE = "`" * 3


class _Card:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {"title": "", "tone": "blue", "elements": []}

    def _add(self, **element: Any) -> "_Card":
        self._data["elements"].append(element)
        return self

    def header(self, *, title: str, template: str = "blue") -> "_Card":
        self._data.update(title=title, tone=template)
        return self

    def markdown(self, text: str) -> "_Card":
        return self._add(type="markdown", text=text)

    def code_block(self, text: str) -> "_Card":
        return self._add(type="code", text=text)

    def table(self, headers: list[str], rows: list[list[str]], **_: Any) -> "_Card":
        return self._add(type="table", headers=headers, rows=rows)

    def divider(self) -> "_Card":
        return self._add(type="divider")

    def note(self, items: list[str]) -> "_Card":
        return self._add(type="note", items=list(items))

    def footer(self, text: str) -> "_Card":
        return self._add(type="note", items=[text])

    def buttons(self, buttons: list[dict[str, Any]]) -> "_Card":
        return self._add(type="buttons", buttons=buttons)

    def build(self) -> dict[str, Any]:
        return self._data


def new_card() -> _Card:
    return _Card()


def mention(user_id: str) -> str:
    """An operator mention inside card or message text."""
    return f"{MENTION_MARK}@{user_id}{MENTION_MARK}" if user_id else "someone"


def link(url: str) -> str:
    """A URL the bot vouches for (an org's console). Any other URL in a message — one
    a signup applicant typed, one in a log — is shown as plain text, not a link."""
    return f"{LINK_MARK}{url}{LINK_MARK}"


def fence(text: str, limit: int = 1500) -> str:
    """The tail of a log as a fenced block the log itself cannot close early."""
    return f"{_FENCE}\n{str(text)[-limit:].replace(_FENCE, '---')}\n{_FENCE}"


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
    ("blob", "artifact bucket"),
    ("schema", "schema init"),
    ("deploy", "stack deploy"),
    ("smoke", "health smoke"),
    ("admin", "admin bootstrap"),
]

# Rehearsal stages (db-rehearse.sh): a dry run against a copy, so they name the
# comparison rather than a roll.
REHEARSE_STAGES: list[tuple[str, str]] = [
    ("backup", "dump the live store"),
    ("clone", "restore into a copy"),
    ("check", "baseline preflight"),
    ("migrate", "migrate the copy"),
    ("compare", "diff against a clean database"),
]

# Restore stages (db-restore.sh). It ends with the org back up, so the last stage shares
# the "deploy" name every other flow ends on.
RESTORE_STAGES: list[tuple[str, str]] = [
    ("quiesce", "scale to zero"),
    ("db", "drop + recreate"),
    ("restore", "load the dump"),
    ("deploy", "scale back up"),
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
    )


def progress(*, title: str, done: list[str], current: str | None, note: str = "",
             stages: list[tuple[str, str]] = STAGES) -> dict[str, Any]:
    """In-place progress card: ✅ finished stages, ⏳ the current one, ▫️ the rest.

    A stage the table does not name still shows, appended as the current line. deploy.sh
    grew stages (plan, backup, migrate, quiesce) that only some paths reach, and listing
    every one of them in every table would show an onboarding a permanent "▫️ quiesce"
    for something it correctly never does."""
    lines = []
    for key, label in stages:
        if key in done:
            lines.append(f"✅ {label}")
        elif key == current:
            lines.append(f"⏳ {label} …")
        else:
            lines.append(f"▫️ {label}")
    known = {key for key, _ in stages}
    for key in done:
        if key not in known:
            lines.append(f"✅ {key}")
    if current and current not in known:
        lines.append(f"⏳ {current} …")
    body = "\n".join(lines)
    if note:
        body += f"\n\n{note}"
    template = "green" if current is None else "blue"
    return (
        new_card()
        .header(title=title[:120], template=template)
        .markdown(body)
        .build()
    )


def upgrade_progress(*, image: str, states: list[tuple[str, ...]], note: str = "",
                     done: bool = False) -> dict[str, Any]:
    """One in-place card for `upgrade` (replaces the per-org message spam).

    `states` is [(org, mark)] or [(org, mark, stage)] with mark an emoji: ✅ done ·
    ❌ failed · ⏳ rolling · ⏸️ not reached · ▫️ pending.

    The optional stage is what the org is doing RIGHT NOW (backup, migrate, deploy…),
    and it exists because a schema-breaking release parks an org between `quiesce` and
    `deploy` for minutes with the service intentionally at zero replicas. A bare ⏳ for
    that whole window looks indistinguishable from a wedged deploy."""
    tag = image.split(":")[-1]
    rows = []
    for state in states:
        org, mark = state[0], state[1]
        stage = state[2] if len(state) > 2 else ""
        rows.append(f"{mark} `{org}`" + (f" — {stage}" if stage else ""))
    body = "\n".join(rows) or "nothing to upgrade"
    failed = any(state[1] == "❌" for state in states)
    template = "red" if failed else ("green" if done else "blue")
    card = new_card().header(title=f"Upgrade → {tag}"[:120], template=template).markdown(body)
    if note:
        card = card.footer(note)
    return card.build()


def success(*, org: str, console: str, admin_email: str, image: str,
            duration_s: float | None = None, readyz_ok: bool | None = None,
            admin_note: str | None = None) -> dict[str, Any]:
    admin_note = admin_note or "password sent to the requester by DM — rotate after first login"
    took = f" · ⏱ {duration_s:g}s" if duration_s is not None else ""
    card = (
        new_card()
        .header(title=f"✅ {org} is live", template="green")
        .markdown(
            f"**Console:** {link(console)}\n"
            f"**Admin:** {admin_email} ({admin_note})\n"
            f"**Image:** `{image}`{took}\n\n"
            f"**Next step for the org:** log into the console and click **Connect Feishu** "
            f"— the link creates/picks their Feishu app and the bot comes online with no "
            f"restart. Then connect Composio/GitHub/Notion the same way."
        )
    )
    # Fold the /readyz warning into this card instead of a separate chat message.
    if readyz_ok is False:
        card = card.note([f"⚠️ /readyz not answering yet — check Postgres and docker service ps {org}_core"])
    return card.build()


def failure(*, title: str, stage: str, log_tail: str, token: str | None,
            restore_hint: str = "") -> dict[str, Any]:
    # "nothing to roll back" is true right up until a migration commits. Past that point
    # the schema HAS moved, the previous image may not be able to read it, and the honest
    # thing to show is where the pre-migration dump is — at the moment it is needed,
    # rather than making someone go looking for the path under a failed deploy.
    body = (
        f"Failed at **{stage}**.\n\n{fence(log_tail)}\n"
        "provision/deploy are idempotent — the swarm keeps the old task on a failed "
        "rolling update; nothing to roll back."
    )
    if restore_hint:
        body = (
            f"Failed at **{stage}**.\n\n{fence(log_tail)}\n"
            f"⚠️ **The migration already committed.** Auto-rollback is off for this "
            f"release — the previous image cannot read the new schema. Roll forward, or "
            f"restore the pre-migration dump:\n`{restore_hint}`"
        )
    card = (
        new_card()
        .header(title=f"❌ {title}"[:120], template="red")
        .markdown(body)
    )
    if token:
        card = card.buttons([
            {"label": "Retry", "style": "primary",
             "action": {"fb": "confirm", "decision": "approve", "token": token}},
        ])
    return card.build()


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
    )


def restore_warning(*, org: str, dump: str, taken_at: str, size: str) -> dict[str, Any]:
    """Armed-restore warning. NO buttons, for the same reason delete_warning has none.

    A restore is not an undo. It is a jump back to a moment in time, and everything the
    org did after that moment stops existing — so the operator types the slug rather than
    taps, and the card says plainly what the cost is instead of implying a safe rollback."""
    return (
        new_card()
        .header(title=f"⚠️ Restore {org} — destructive"[:120], template="red")
        .markdown(
            f"**Dump:** `{dump}`\n"
            f"**Taken:** {taken_at} · {size}\n\n"
            f"This REPLACES the live database:\n"
            f"- every write to `{org}` since {taken_at} is **discarded**\n"
            f"- `{org}` is **down** for the length of the restore\n"
            f"- the schema goes back to the revision the dump holds\n\n"
            f"Type `restore {org} {dump.split('/')[-1]} confirm` within 5 minutes. "
            "Anything else (or silence) cancels."
        )
        .build()
    )


def db_survey(*, target: str, table: str) -> dict[str, Any]:
    """The fleet's schema state. Read-only, so no confirmation and no buttons."""
    flagged = "AHEAD OF BASELINE" in table or "BOOT-DDL" in table
    return (
        new_card()
        .header(title=f"Schema — {target}"[:120],
                template="orange" if flagged else "blue")
        .markdown(fence(table, 2500))
        .build()
    )


def rehearsal(*, org: str, image: str, verdict: str, body: str) -> dict[str, Any]:
    """The result of migrating a COPY of an org's database.

    Three outcomes, not two, because "the rehearsal did not finish" and "the rehearsal
    finished and the answer is bad" call for completely different next moves and must not
    wear the same card. `clean` = the copy landed on the same shape as a clean database.
    `differs` = it reached the right head carrying something else, which is the #557
    failure exactly — right head, no missing column, silently wrong store. `failed` = the
    rehearsal itself broke, and nothing has been learned about the org."""
    header, template, tail = {
        "clean": (f"✅ Rehearsal clean — {org}", "green", ""),
        "differs": (f"🛑 Rehearsal DIFFERS — {org}", "red",
                    "\n\nThis org would NOT land on the shape a clean database lands on. "
                    "Deploying it converges nothing — decide what to do with the store "
                    "first."),
        "failed": (f"⚠️ Rehearsal did not finish — {org}", "orange",
                   "\n\nThe rehearsal broke before it could compare anything, so this "
                   "says NOTHING about the org's schema. Fix the rehearsal and re-run it "
                   "— do not read a silence as a pass."),
    }[verdict]
    return (
        new_card()
        .header(title=header[:120], template=template)
        .markdown(f"**Image:** `{image.split(':')[-1]}`\n\n{fence(body, 2200)}" + tail)
        .build()
    )


def backups(*, org: str, rows: list[tuple[str, str, str]]) -> dict[str, Any]:
    """`backups [org]` — the ids `restore` takes. rows = [(id, age, size)]."""
    if not rows:
        body = f"No dumps for `{org}`. One is taken automatically by any deploy that migrates."
    else:
        body = "\n".join(f"`{name}` · {age} · {size}" for name, age, size in rows)
    return (
        new_card()
        .header(title=f"Backups — {org}"[:120], template="blue")
        .markdown(body)
        .build()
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
    """`ls` — fleet overview as one compact table."""
    unhealthy = any(r.healthy is False for r in rows)
    attention = warnings or any(r.update_available or r.tag is None for r in rows)
    template = "red" if unhealthy else ("orange" if attention else "green")

    card = new_card().header(title=f"Fleet — {len(rows)} orgs", template=template)
    table_rows: list[list[str]] = []
    for r in rows:
        if r.tag is None:
            table_rows.append(["▫️", f"`{r.org}`", r.channel, "*not provisioned*", "—"])
            continue
        core = r.services.get("core", "?")
        core_cell = f"**{core}**❗" if _degraded(core) else core
        image = f"`{r.tag}`" + (" ⬆️" if r.update_available else "")
        table_rows.append([_health_mark(r.healthy), f"`{r.org}`", r.channel, image, core_cell])
    if table_rows:
        card = card.table(["", "org", "chan", "image", "core"], table_rows, page_size=10)
    else:
        card = card.markdown("no orgs on the fleet")

    footer = []
    if latest_tag:
        footer.append(f"latest main `{latest_tag}`")
    if shared:
        footer.append("shared — " + " · ".join(
            f"{s.stack} {s.replicas}" for s in sorted(shared, key=lambda s: s.stack)))
    if footer:
        card = card.footer(" · ".join(footer))
    for w in warnings:
        card = card.note([f"⚠️ {w}"])
    return card.build()


def org_status(*, status: Any, console: str) -> dict[str, Any]:
    """`status <org>` — detail card built from a fleet_status.OrgStatus."""
    running = [t for t in status.tasks if t.desired == "Running"]
    failed = [t for t in status.tasks if t.error][-5:]
    template = ("orange" if status.healthy is None
                else "green" if status.healthy else "red")

    card = (
        new_card()
        .header(title=f"{status.org} — status"[:120], template=template)
        .markdown(f"**Console** {link(console)}")
        .note([
            f"channel {status.channel}",
            f"image {status.tag or 'not provisioned'}",
            f"readyz {_health_mark(status.healthy)}",
        ])
    )
    if running:
        card = card.divider().table(
            ["task", "state", "node"],
            [[f"`{t.name}`", t.current, t.node or "?"] for t in running], page_size=10)
    if failed:
        card = (card.divider().markdown("**Recent failures**")
                .code_block("\n".join(f"{t.name}: {t.error[:200]}" for t in failed)))
    for w in status.warnings:
        card = card.note([f"⚠️ {w}"])
    return card.build()


def fleet_stats(*, report: Any) -> dict[str, Any]:
    """`stats` — per-node/host/per-stack resources as tables + grey notes."""
    card = new_card().header(
        title="Fleet stats", template="orange" if report.warnings else "green")
    if report.per_node:
        rows = []
        for n in report.per_node:
            name = f"`{n.hostname}`" + (" ⭐" if n.is_self else "")
            role = n.role + (f"/{n.manager_status}" if n.manager_status else "")
            rows.append([name, role, f"{n.state}/{n.availability}", f"{n.cpus:g}",
                         n.mem_h, str(n.tasks), n.live or n.live_note or "—"])
        card = card.markdown("**Nodes**").table(
            ["node", "role", "status", "cpu", "mem", "tasks", "live"], rows, page_size=10)
    if report.per_stack:
        card = card.divider().markdown("**Per stack**").table(
            ["stack", "cpu · mem"],
            [[f"`{stack}`", usage] for stack, usage in report.per_stack], page_size=10)
    card = card.divider().markdown("**Host (manager)**").note([
        report.load,
        report.memory,
        report.disk,
    ])
    if report.docker_df:
        card = card.footer(report.docker_df)
    for w in report.warnings:
        card = card.note([f"⚠️ {w}"])
    return card.build()


def org_logs(*, org: str, service: str, lines: int, report: Any) -> dict[str, Any]:
    """`logs <org>` — recent task events (why it died) above the log tail."""
    card = new_card().header(
        title=f"{org}_{service} — last {lines} lines"[:120], template="blue")
    if report.events:
        card = card.markdown("**Recent task events**\n" + "\n".join(report.events)).divider()
    card = card.code_block(report.tail)
    for w in report.warnings:
        card = card.note([f"⚠️ {w}"])
    return card.build()


def op_history(*, records: list[Any], org: str | None = None) -> dict[str, Any]:
    """`history` — recent fleet operations with durations, newest first, as a table."""
    scope = f" — `{org}`" if org else ""
    card = new_card().header(title=f"Op history{scope}"[:120], template="blue")
    if not records:
        return card.markdown(f"No recorded operations yet{scope}.").build()
    rows = [[("✅" if r.ok else "❌"), f"`{r.kind}`", f"`{r.org}`",
             f"{r.duration_s:g}s", _ago(r.ts_epoch)] for r in records]
    card = card.table(["", "op", "org", "dur", "when"], rows, page_size=10)
    top = records[0]
    if top.stages:
        card = card.footer(f"latest ({top.kind} {top.org}): "
                           + " · ".join(f"{s} {d:g}s" for s, d in top.stages))
    return card.build()


def decided(*, title: str, approved: bool, status: str) -> dict[str, Any]:
    """Replace a confirm card the instant it is decided (buttons gone)."""
    mark = "✅ Confirmed" if approved else "❌ Cancelled"
    return (
        new_card()
        .header(title=f"{mark} — {title}"[:120],
                template="green" if approved else "red")
        .markdown(status)
        .build()
    )


# ------------------------------------------------------------ self-serve signups (#160)

_MD_SPECIAL = "\\`*_~[]()#>|!"


def _one_line(value: str, limit: int) -> str:
    text = "".join(c for c in str(value) if c >= " " or c in "\t\n\r")
    return " ".join(text.split())[:limit]


def plain(value: str, limit: int = 80) -> str:
    """Customer text in a plain-text field (card titles): one line, no escaping needed."""
    return _one_line(value, limit)


def md_escape(value: str, limit: int = 300) -> str:
    """Customer-typed text inside a card: no markdown, no mentions or links, one line."""
    text = _one_line(value, limit)
    text = text.replace("<", "‹").replace(">", "›")
    return "".join(f"\\{c}" if c in _MD_SPECIAL else c for c in text)


_PLATFORMS = {"feishu": "Feishu", "lark": "Lark", "other": "⚠️ other (not Feishu/Lark)"}


def signup_review(*, row: dict[str, Any], console: str, capacity: str,
                  problem: str = "") -> dict[str, Any]:
    """The approval card for one verified request. Taps carry the request id, not a
    pending token: the landing store is the source of truth, so the card survives a
    bot restart and a second tap can never deploy twice (compare-and-swap)."""
    sid = row["id"]
    use_case = md_escape(row.get("use_case") or "—", 500)
    body = (
        f"**Company:** {md_escape(row['company'])}\n"
        f"**Contact:** {md_escape(row['contact'])} · {md_escape(row['email'])}\n"
        f"**Subdomain:** `{row['slug_requested']}` → {link(console)}\n"
        f"**Chat:** {_PLATFORMS.get(row.get('platform', ''), md_escape(row.get('platform', '')))}"
        f" · **Team:** {md_escape(row.get('team_size', ''))}\n"
        f"**Use case:** {use_case}\n\n"
        f"**Capacity:** {capacity}"
    )
    if problem:
        body += f"\n\n⚠️ {problem}"
    card = (
        new_card()
        .header(title=f"New signup: {plain(row['company'])}"[:120],
                template="orange" if problem else "blue")
        .markdown(body)
        .buttons([
            {"label": "Approve", "style": "primary",
             "action": {"fb": "signup", "decision": "approve", "id": sid}},
            {"label": "Reject", "style": "danger",
             "action": {"fb": "signup", "decision": "reject", "id": sid}},
        ])
        .note([f"id {sid} · expires 48h after posting · other subdomain: "
               f"signup approve {sid[:8]} <slug>"])
    )
    return card.build()


def signup_decided(*, company: str, approved: bool, status: str) -> dict[str, Any]:
    mark = "✅ Approved" if approved else "❌ Rejected"
    return (
        new_card()
        .header(title=f"{mark} — {plain(company)}"[:120],
                template="green" if approved else "red")
        .markdown(status)
        .build()
    )


def signup_closed(*, sid: str, title: str, status: str) -> dict[str, Any]:
    """A review card that can no longer be acted on (expired, handled elsewhere)."""
    return (
        new_card()
        .header(title=title[:120], template="grey")
        .markdown(status)
        .note([f"id {sid}"])
        .build()
    )
