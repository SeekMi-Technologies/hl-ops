"""Command registry — text parsing and card-action routing.

Adding a command = one entry in COMMANDS (parser + handler), the same
registry-not-branches shape as the app repo's PROVIDERS.

Read-only commands (dm_ok=True) also work in a DM from an allowlisted operator —
peer-visible audit matters for fleet mutations, not for reads. Mutations stay
ops-channel-only.

The same text reaches dispatch three ways: `@fleetbot deploy …` in the ops channel,
`deploy …` in the operator's DM with the bot, and `/fleet deploy …` (the one slash
command in bot/slack-manifest.yml, there for discovery).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable

from . import cards, fleet_status, gitops

if TYPE_CHECKING:
    from .app import FleetBot

log = logging.getLogger("fleetbot.commands")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

HELP = """\
**hl fleet bot** — Hidden Layer org operations

`deploy <org> <admin_email> [github_repo] [image]` — onboard a new org end-to-end
`retry <org>` — re-run provisioning for an org that failed mid-onboarding
`redeploy <org>` — rolling redeploy at the org's current image (config pickup)
`upgrade <org>|all` — roll org(s) onto the newest shared main image
`delete <org>` — offboard an org (destructive; asks you to type `delete <org> confirm`)
`schema [org|all]` — what would migrate, what needs downtime, what is drifted
`rehearse <org> [image]` — migrate a COPY and diff it against a clean database
`backup <org>` — dump the org's database now (deploys that migrate do this themselves)
`backups [org]` — the dumps on disk, newest first (these are `restore`'s ids)
`restore <org> <dump>` — reload from a dump (destructive; asks you to type `... confirm`)
`ls` — fleet overview: orgs, versions, replicas, health
`status <org>` — one org in detail: tasks, failures, health
`stats` — node + host + per-stack resource usage
`logs <org> [lines]` — tail the org core's logs
`history [org] [n]` — recent fleet operations + how long they took
`signups` — open self-serve requests from stevinhq.com (review cards post themselves)
`signup approve <id> [slug]` / `signup reject <id>` / `signup reopen <id>` — act on one
`help` — this message

In the ops channel, mention me first (`@fleetbot ls`) or use `/fleet ls`; a `/fleet`
command is announced in the channel with your name (not its arguments), since nobody
else sees you type it.

Read-only commands (`ls`, `status`, `stats`, `logs`, `history`, `schema`, `backups`,
`signups`, `help`) also work in our DM. Everything that changes the fleet, and every
button, is ops-channel only.

Before a release that changes the schema: `schema all` → fix anything flagged → then
`rehearse <org>` and `upgrade <org>` one org at a time. `upgrade all` refuses on its own
when the release needs downtime.

New org's Feishu app? Not needed here — after deploy the org connects it themselves
from their console ("Connect Feishu"). Docs: hl-ops README §B/§G.
"""


@dataclass(frozen=True)
class Command:
    name: str
    handler: Callable[["FleetBot", str, str, list[str]], Awaitable[None]]
    usage: str
    dm_ok: bool = False  # read-only commands allowed outside the ops channel


async def _help(bot: "FleetBot", chat_id: str, _sender: str, _args: list[str]) -> None:
    await bot.send(chat_id, HELP)


async def _deploy(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) < 2 or not _EMAIL_RE.fullmatch(args[1]):
        await bot.send(chat_id, "usage: `deploy <org> <admin_email> [github_repo] [image]`")
        return
    org, admin_email = args[0], args[1]
    github_repo = args[2] if len(args) > 2 else ""
    image = args[3] if len(args) > 3 else None
    await bot.deploy_flow.request_deploy(
        chat_id=chat_id, requester=sender, org=org,
        admin_email=admin_email, github_repo=github_repo, image=image)


async def _retry(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) != 1:
        await bot.send(chat_id, "usage: `retry <org>`")
        return
    await bot.deploy_flow.request_retry(chat_id=chat_id, requester=sender, org=args[0])


async def _redeploy(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) != 1:
        await bot.send(chat_id, "usage: `redeploy <org>`")
        return
    await bot.deploy_flow.request_redeploy(chat_id=chat_id, requester=sender, org=args[0])


async def _upgrade(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    # `upgrade all anyway` — the override for a release that needs downtime, spelled as a
    # word the operator has to mean rather than a flag they can autocomplete past.
    force = len(args) == 2 and args[1].lower() == "anyway"
    if len(args) != 1 and not force:
        await bot.send(chat_id, "usage: `upgrade <org>` or `upgrade all` "
                                "(`upgrade all anyway` overrides a downtime refusal)")
        return
    await bot.upgrade_flow.request(chat_id=chat_id, requester=sender, target=args[0],
                                   force=force)


async def _delete(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) == 1:
        await bot.delete_flow.request(chat_id=chat_id, requester=sender, org=args[0])
        return
    if len(args) == 2 and args[1].lower() == "confirm":
        await bot.delete_flow.confirm(chat_id=chat_id, requester=sender, org=args[0])
        return
    await bot.send(chat_id, "usage: `delete <org>` — then `delete <org> confirm` "
                            "within 5 min")


async def _rehearse(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if not 1 <= len(args) <= 2:
        await bot.send(chat_id, "usage: `rehearse <org> [image]`")
        return
    await bot.schema_flow.rehearse(chat_id=chat_id, requester=sender, org=args[0],
                                   image=args[1] if len(args) > 1 else "")


async def _backup(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) != 1:
        await bot.send(chat_id, "usage: `backup <org>`")
        return
    await bot.schema_flow.backup(chat_id=chat_id, requester=sender, org=args[0])


async def _restore(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    # Typed confirmation, exactly like `delete` — a restore discards every write made
    # since the dump, so it must not be reachable by tapping a card.
    if len(args) == 2:
        await bot.schema_flow.request_restore(chat_id=chat_id, requester=sender,
                                              org=args[0], dump_id=args[1])
        return
    if len(args) == 3 and args[2].lower() == "confirm":
        await bot.schema_flow.confirm_restore(chat_id=chat_id, org=args[0],
                                              dump_id=args[1], requester=sender)
        return
    await bot.send(chat_id, "usage: `restore <org> <dump>` — then "
                            "`restore <org> <dump> confirm` within 5 min "
                            "(`backups <org>` lists the ids)")


# ---------------------------------------------------------- read-only commands
# No confirm cards, no exec_lock, no busy_orgs — safe concurrently, even mid-deploy.


async def _schema(bot: "FleetBot", chat_id: str, _sender: str, args: list[str]) -> None:
    if len(args) > 1:
        await bot.send(chat_id, "usage: `schema [org|all]`")
        return
    await bot.schema_flow.survey(chat_id=chat_id, target=args[0] if args else "all")


async def _backups(bot: "FleetBot", chat_id: str, _sender: str, args: list[str]) -> None:
    if len(args) != 1:
        await bot.send(chat_id, "usage: `backups <org>`")
        return
    await bot.schema_flow.list_backups(chat_id=chat_id, org=args[0])


async def _ls(bot: "FleetBot", chat_id: str, _sender: str, _args: list[str]) -> None:
    try:
        rows, shared, latest_tag, warnings = await fleet_status.gather_ls(bot.cfg)
    except fleet_status.FleetStatusError as exc:
        await bot.send(chat_id, f"❌ {exc}")
        return
    await bot.send_card(chat_id, cards.fleet_ls(
        rows=rows, shared=shared, latest_tag=latest_tag, warnings=warnings))


async def _status(bot: "FleetBot", chat_id: str, _sender: str, args: list[str]) -> None:
    if len(args) != 1:
        await bot.send(chat_id, "usage: `status <org>`")
        return
    try:
        status = await fleet_status.gather_status(bot.cfg, args[0])
    except fleet_status.FleetStatusError as exc:
        await bot.send(chat_id, f"❌ {exc}")
        return
    if status is None:
        await bot.send(chat_id, f"❌ unknown org `{args[0]}` — try `ls`")
        return
    await bot.send_card(chat_id, cards.org_status(
        status=status, console=gitops.org_url(bot.cfg.repo_dir, status.org)))


async def _stats(bot: "FleetBot", chat_id: str, _sender: str, _args: list[str]) -> None:
    report = await fleet_status.gather_stats(bot.cfg)
    await bot.send_card(chat_id, cards.fleet_stats(report=report))


async def _logs(bot: "FleetBot", chat_id: str, _sender: str, args: list[str]) -> None:
    usage = "usage: `logs <org> [lines]`"
    if not 1 <= len(args) <= 3:
        await bot.send(chat_id, usage)
        return
    org, service, lines = args[0], "core", 50
    rest = args[1:]
    # Optional service arg (only `core` today) — tolerated so `logs acme core 100` still
    # works, but `logs acme 100` is the common form: a leading number is the line count.
    if rest and rest[0] in fleet_status.ORG_SERVICES:
        service, rest = rest[0], rest[1:]
    if rest:
        try:
            lines = max(1, min(int(rest[0]), fleet_status.LOGS_MAX_LINES))
        except ValueError:
            await bot.send(chat_id, usage)
            return
    try:
        report = await fleet_status.gather_logs(bot.cfg, org, service, lines)
    except fleet_status.FleetStatusError as exc:
        await bot.send(chat_id, f"❌ {exc} — unknown org? try `ls`")
        return
    await bot.send_card(chat_id, cards.org_logs(
        org=org, service=service, lines=lines, report=report))


async def _history(bot: "FleetBot", chat_id: str, _sender: str, args: list[str]) -> None:
    org: str | None = None
    n = 10
    rest = list(args)
    if rest and not rest[0].isdigit():   # `history acme` vs `history 20`
        org = rest.pop(0)
    if rest:
        try:
            n = max(1, min(int(rest[0]), 50))
        except ValueError:
            await bot.send(chat_id, "usage: `history [org] [n]`")
            return
    records = bot.metrics.recent(org=org, limit=n)
    await bot.send_card(chat_id, cards.op_history(records=records, org=org))


async def _signups(bot: "FleetBot", chat_id: str, _sender: str, _args: list[str]) -> None:
    if bot.signup_flow is None:
        await bot.send(chat_id, "self-serve signups are not enabled on this bot")
        return
    await bot.signup_flow.refresh()
    await bot.send(chat_id, bot.signup_flow.summary())


async def _signup(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    usage = "usage: `signup approve <id> [slug]` | `signup reject <id>` | `signup reopen <id>`"
    flow = bot.signup_flow
    if flow is None:
        await bot.send(chat_id, "self-serve signups are not enabled on this bot")
        return
    if len(args) < 2 or args[0] not in ("approve", "reject", "reopen"):
        await bot.send(chat_id, usage)
        return
    verb, ref = args[0], args[1]
    if verb == "reopen":
        # An expired request is no longer in the open list: take the full id from its card.
        await flow.reopen(ref)
        return
    await flow.refresh()
    matches = flow.find(ref)
    if len(matches) != 1:
        await bot.send(chat_id, f"❌ `{ref}` matches {len(matches)} open requests — "
                                "use more of the id (≥6 chars), see `signups`")
        return
    if verb == "approve":
        await flow.approve(matches[0], sender, slug=args[2] if len(args) > 2 else None)
    else:
        await flow.reject(matches[0], sender)


COMMANDS: dict[str, Command] = {
    "help": Command("help", _help, "help", dm_ok=True),
    "deploy": Command("deploy", _deploy, "deploy <org> <admin_email> [repo] [image]"),
    "retry": Command("retry", _retry, "retry <org>"),
    "redeploy": Command("redeploy", _redeploy, "redeploy <org>"),
    "upgrade": Command("upgrade", _upgrade, "upgrade <org>|all"),
    "delete": Command("delete", _delete, "delete <org>  (then: delete <org> confirm)"),
    "rehearse": Command("rehearse", _rehearse, "rehearse <org> [image]"),
    "backup": Command("backup", _backup, "backup <org>"),
    "restore": Command("restore", _restore,
                       "restore <org> <dump>  (then: restore <org> <dump> confirm)"),
    "schema": Command("schema", _schema, "schema [org|all]", dm_ok=True),
    "backups": Command("backups", _backups, "backups <org>", dm_ok=True),
    "ls": Command("ls", _ls, "ls — fleet overview", dm_ok=True),
    "status": Command("status", _status, "status <org>", dm_ok=True),
    "stats": Command("stats", _stats, "stats — node/host resources", dm_ok=True),
    "logs": Command("logs", _logs, "logs <org> [lines]", dm_ok=True),
    "history": Command("history", _history, "history [org] [n]", dm_ok=True),
}
COMMANDS["signups"] = Command(
    "signups", _signups, "signups", dm_ok=True)
COMMANDS["signup"] = Command(
    "signup", _signup, "signup approve <id> [slug] | reject <id> | reopen <id>")
COMMANDS["list"] = COMMANDS["ls"]  # alias


def lookup(text: str) -> Command | None:
    """The command a line of text names, if any (a leading slash is optional)."""
    parts = text.strip().split()
    return COMMANDS.get(parts[0].lower().removeprefix("/")) if parts else None


# The only argument words repeated when a command is announced or logged. Everything
# an operator types freely — a slug, an email, an image, or a password pasted into the
# wrong box — is shown as "…": no pattern can tell a short secret from a slug. The
# cards the command goes on to post name the org and the rest, after validation.
_AUDIT_WORDS = frozenset({"all", "anyway", "confirm", "approve", "reject", "reopen"})


def audit_text(text: str) -> str:
    """A command line as it may be shown to the ops channel or written to the log."""
    parts = text.strip().split()
    command = lookup(text)
    if command is None:
        return ""
    shown = [parts[0].lower().removeprefix("/")]
    for arg in parts[1:]:
        word = arg.lower() if arg.lower() in _AUDIT_WORDS else "…"
        if word != "…" or shown[-1] != "…":
            shown.append(word)
    return " ".join(shown)


async def dispatch(bot: "FleetBot", *, chat_id: str, sender: str, text: str,
                   in_ops_chat: bool = True) -> None:
    parts = text.strip().split()
    if not parts:
        return
    command = lookup(text)
    if command is None:
        await bot.send(chat_id, f"unknown command `{parts[0]}` — try `help`")
        return
    if not in_ops_chat and not command.dm_ok:
        log.warning("denied: mutation %s outside ops channel (sender=%s)",
                    command.name, sender)
        await bot.send(chat_id, f"🚫 `{command.name}` is a fleet mutation — "
                                "run it in the ops channel so it stays peer-visible.")
        return
    log.info("command %s from %s%s: %s", command.name, sender,
             "" if in_ops_chat else " (DM)", audit_text(text))
    await command.handler(bot, chat_id, sender, parts[1:])
