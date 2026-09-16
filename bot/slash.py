"""Slash-command panel sync — keep Feishu's native "/" picker in step with COMMANDS.

The panel is pure discovery UX: picking a command fills "/<name>" into the
composer (args stay free-typed, which is why each PanelSpec.desc carries its
usage tail), and the invocation arrives as an ordinary message — dispatch only
had to learn to strip the leading "/".

Sync reconciles at boot: create missing commands, PATCH descriptions/icons that
drifted, DELETE names the bot no longer offers (a stale entry would answer
"unknown command" to everyone who picks it). It never raises — without the
`application:app_slash_command` scopes granted + the app version republished,
every call fails, and typed commands must keep working regardless.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lark_channel.core import AccessTokenType, HttpMethod
from lark_channel.core.model import BaseRequest

from .commands import COMMANDS, PanelSpec

if TYPE_CHECKING:
    from lark_channel import FeishuChannel

log = logging.getLogger("fleetbot.slash")

_PATH = "/open-apis/application/v7/app_slash_commands"  # plural per the doc


@dataclass(frozen=True)
class _Plan:
    create: list[str] = field(default_factory=list)
    update: list[tuple[str, str]] = field(default_factory=list)  # (name, command_id)
    delete: list[tuple[str, str]] = field(default_factory=list)  # (name, command_id)


def _payload(name: str, spec: PanelSpec, *, with_name: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "description": {
            "default_value": spec.desc,
            "i18n": {"en_us": spec.desc, "zh_cn": spec.desc_zh or spec.desc},
        },
        # icon is a sibling of description — nesting it inside is a doc bug.
        "icon": {"icon_key": spec.icon},
    }
    if with_name:
        body["command"] = name
    return body


def desired() -> dict[str, PanelSpec]:
    """Command names the panel should offer → their spec. Aliases (a dict entry
    whose key isn't the command's own name) stay typed-only."""
    return {name: c.panel for name, c in COMMANDS.items()
            if c.panel is not None and c.name == name}


def diff(existing: list[dict[str, Any]],
         wanted: dict[str, PanelSpec]) -> _Plan:
    """Pure reconcile logic — unit-testable without any Feishu calls.

    `existing` is the raw `items` array from the list API."""
    plan = _Plan()
    seen = {item.get("command"): item.get("command_id") for item in existing}
    for name, spec in wanted.items():
        command_id = seen.get(name)
        if command_id is None:
            plan.create.append(name)
            continue
        item = next(i for i in existing if i.get("command") == name)
        description = item.get("description") or {}
        desc = description.get("default_value", "")
        i18n = description.get("i18n") or {}
        en = i18n.get("en_us", "")
        zh = i18n.get("zh_cn", "")
        icon = (item.get("icon") or {}).get("icon_key", "")
        if (desc != spec.desc or en != spec.desc or icon != spec.icon
                or zh != (spec.desc_zh or spec.desc)):
            plan.update.append((name, command_id))
    for item in existing:
        if item.get("command") not in wanted and item.get("command_id"):
            plan.delete.append((item["command"], item["command_id"]))
    return plan


async def _call(sdk: "FeishuChannel", method: HttpMethod, path: str,
                body: dict[str, Any] | None = None) -> dict[str, Any]:
    req = BaseRequest()
    req.http_method = method
    req.uri = path
    req.token_types = {AccessTokenType.TENANT}
    if body is not None:
        req.body = body
    resp = await sdk.client.arequest(req)
    if not resp.success():
        raise RuntimeError(
            f"{method.name} {path}: code={resp.code} msg={resp.msg} "
            f"logid={resp.get_log_id()}")
    if resp.raw is None or resp.raw.content is None:
        return {}
    try:
        return json.loads(bytes(resp.raw.content)).get("data") or {}
    except (ValueError, TypeError):
        return {}


async def _list(sdk: "FeishuChannel") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token = ""
    while True:
        req = BaseRequest()
        req.http_method = HttpMethod.GET
        req.uri = _PATH
        req.token_types = {AccessTokenType.TENANT}
        req.add_query("page_size", 100)
        if page_token:
            req.add_query("page_token", page_token)
        resp = await sdk.client.arequest(req)
        if not resp.success():
            raise RuntimeError(f"GET {_PATH}: code={resp.code} msg={resp.msg} "
                               f"logid={resp.get_log_id()}")
        data: dict[str, Any] = {}
        if resp.raw is not None and resp.raw.content:
            data = json.loads(bytes(resp.raw.content)).get("data") or {}
        items.extend(data.get("items") or [])
        page_token = data.get("page_token") or ""
        if not page_token or not data.get("has_more"):
            return items


async def sync_panel(sdk: "FeishuChannel") -> None:
    """Reconcile the app's slash panel with COMMANDS. Never raises."""
    wanted = desired()
    try:
        plan = diff(await _list(sdk), wanted)
        created = updated = removed = failed = 0
        for name in plan.create:
            try:
                await _call(sdk, HttpMethod.POST, _PATH,
                            _payload(name, wanted[name], with_name=True))
                created += 1
                log.info("slash panel: registered /%s", name)
            except RuntimeError as exc:
                failed += 1
                # 40000000 "command already exists" — a racing replica won; harmless.
                log.warning("slash panel: register /%s failed: %s", name, exc)
        for name, command_id in plan.update:
            try:
                await _call(sdk, HttpMethod.PATCH, f"{_PATH}/{command_id}",
                            _payload(name, wanted[name], with_name=False))
                updated += 1
                log.info("slash panel: updated /%s", name)
            except RuntimeError as exc:
                failed += 1
                log.warning("slash panel: update /%s failed: %s", name, exc)
        for name, command_id in plan.delete:
            try:
                await _call(sdk, HttpMethod.DELETE, f"{_PATH}/{command_id}")
                removed += 1
                log.info("slash panel: removed stale /%s", name)
            except RuntimeError as exc:
                failed += 1
                log.warning("slash panel: delete /%s failed: %s", name, exc)
        log.info("slash panel synced: %d wanted, %d created, %d updated, "
                 "%d removed%s", len(wanted), created, updated, removed,
                 f", {failed} failed" if failed else "")
    except Exception as exc:
        log.warning("slash panel sync skipped — typed commands still work: %s", exc)
