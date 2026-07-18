"""Card builders — every interactive surface the bot shows, in one place.

Mirrors the app repo's confirm-card pattern (Hidden_Layer_Internal encoder/channels/
feishu.py): buttons carry a small dict that round-trips through the cardAction event;
ours are namespaced `{"fb": ...}` so the two bots' cards can never confuse each other.
A decided card is always REPLACED (buttons removed) before the slow work runs, so a
second tap is impossible.
"""
from __future__ import annotations

from typing import Any

from lark_channel import new_card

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


def success(*, org: str, domain: str, admin_email: str, image: str) -> dict[str, Any]:
    console = f"https://{org}.hl.{domain}"
    return (
        new_card()
        .header(title=f"✅ {org} is live", template="green")
        .markdown(
            f"**Console:** {console}\n"
            f"**Admin:** {admin_email} (password DM'd to the requester — rotate after "
            f"first login)\n"
            f"**Image:** `{image}`\n\n"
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


def offboarded(*, org: str, removed: list[str], sha: str) -> dict[str, Any]:
    checklist = "\n".join(f"✅ {item}" for item in removed)
    return (
        new_card()
        .header(title=f"🗑️ {org} offboarded"[:120], template="green")
        .markdown(
            f"{checklist}\n\n"
            f"**Manual cleanup reminders:** cancel the org's Stripe subscription · "
            f"retire the org's Feishu app · Langfuse traces for env `{org}` age out via "
            f"retention.\n\n"
            f"Removal commit `{sha}` — `orgs/{org}` stays recoverable from git history."
        )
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
