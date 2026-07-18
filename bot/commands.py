"""Command registry — text parsing and card-action routing.

Adding a command = one entry in COMMANDS (parser + handler name), the same
registry-not-branches shape as the app repo's PROVIDERS. Future: status, list.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable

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
`help` — this message

New org's Feishu app? Not needed here — after deploy the org connects it themselves
from their console ("Connect Feishu"). Docs: hl-ops README §B/§G.
"""


@dataclass(frozen=True)
class Command:
    name: str
    handler: Callable[["FleetBot", str, str, list[str]], Awaitable[None]]
    usage: str


async def _help(bot: "FleetBot", chat_id: str, _sender: str, _args: list[str]) -> None:
    await bot.send(chat_id, HELP)


async def _deploy(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) < 2 or not _EMAIL_RE.fullmatch(args[1]):
        await bot.send(chat_id, "usage: `deploy <org> <admin_email> [github_repo] [image]`")
        return
    org, admin_email = args[0], args[1]
    github_repo = args[2] if len(args) > 2 else \
        "https://github.com/SeekMi-Technologies/Hidden_Layer_Internal"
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
    if len(args) != 1:
        await bot.send(chat_id, "usage: `upgrade <org>` or `upgrade all`")
        return
    await bot.upgrade_flow.request(chat_id=chat_id, requester=sender, target=args[0])


async def _delete(bot: "FleetBot", chat_id: str, sender: str, args: list[str]) -> None:
    if len(args) == 1:
        await bot.delete_flow.request(chat_id=chat_id, requester=sender, org=args[0])
        return
    if len(args) == 2 and args[1].lower() == "confirm":
        await bot.delete_flow.confirm(chat_id=chat_id, requester=sender, org=args[0])
        return
    await bot.send(chat_id, "usage: `delete <org>` — then `delete <org> confirm` "
                            "within 5 min")


COMMANDS: dict[str, Command] = {
    "help": Command("help", _help, "help"),
    "deploy": Command("deploy", _deploy, "deploy <org> <admin_email> [repo] [image]"),
    "retry": Command("retry", _retry, "retry <org>"),
    "redeploy": Command("redeploy", _redeploy, "redeploy <org>"),
    "upgrade": Command("upgrade", _upgrade, "upgrade <org>|all"),
    "delete": Command("delete", _delete, "delete <org>  (then: delete <org> confirm)"),
}


async def dispatch(bot: "FleetBot", *, chat_id: str, sender: str, text: str) -> None:
    parts = text.strip().split()
    if not parts:
        return
    command = COMMANDS.get(parts[0].lower())
    if command is None:
        await bot.send(chat_id, f"unknown command `{parts[0]}` — try `help`")
        return
    log.info("command %s from %s: %r", command.name, sender, text[:120])
    await command.handler(bot, chat_id, sender, parts[1:])
