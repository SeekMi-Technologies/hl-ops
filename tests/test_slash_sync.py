"""Unit tests for bot/slash.py + the "/" dispatch path — no network.

The panel is pure discovery UX over the existing registry, so what's worth
pinning is the reconcile plan (create/update/delete off one list call) and that
a "/cmd" message routes exactly like "cmd". The Feishu calls themselves are a
thin wrapper over the SDK's authenticated request — exercised live by the
sync's log line, not here.
"""
import asyncio
from types import SimpleNamespace

from bot import commands, slash
from bot.commands import PanelSpec


def _item(name, command_id, desc="", en="", zh="", icon=""):
    return {"command": name, "command_id": command_id,
            "description": {"default_value": desc,
                            "i18n": {"en_us": en, "zh_cn": zh}},
            "icon": {"icon_key": icon}}


def test_desired_covers_every_command_but_not_aliases():
    wanted = slash.desired()
    assert set(wanted) == {
        "help", "deploy", "retry", "redeploy", "upgrade", "delete", "rehearse",
        "backup", "restore", "schema", "backups", "ls", "status", "stats",
        "logs", "history", "signups", "signup"}
    assert "list" not in wanted          # the ls alias stays typed-only


def test_diff_creates_missing_and_deletes_stale():
    wanted = {"ls": PanelSpec("overview", "home_outlined")}
    existing = [_item("stale", "9")]
    plan = slash.diff(existing, wanted)
    assert plan.create == ["ls"] and plan.update == []
    assert plan.delete == [("stale", "9")]


def test_diff_patches_only_on_real_drift():
    spec = PanelSpec("overview", "home_outlined", "机队总览")
    wanted = {"ls": spec}
    in_sync = _item("ls", "1", desc="overview", en="overview",
                    zh="机队总览", icon="home_outlined")
    assert slash.diff([in_sync], wanted) == slash._Plan()
    for field, drifted in (("desc", "old copy"), ("en", "old copy"),
                           ("icon", "robot_outlined"), ("zh", "旧文案")):
        item = _item("ls", "1", desc="overview", en="overview",
                     zh="机队总览", icon="home_outlined")
        if field == "desc":
            item["description"]["default_value"] = drifted
        elif field == "en":
            item["description"]["i18n"]["en_us"] = drifted
        elif field == "zh":
            item["description"]["i18n"]["zh_cn"] = drifted
        else:
            item["icon"]["icon_key"] = drifted
        assert slash.diff([item], wanted).update == [("ls", "1")], field


def test_payload_shape_matches_the_openapi_doc():
    body = slash._payload("deploy",
                          PanelSpec("onboard", "add-ai_outlined", "部署"),
                          with_name=True)
    # icon is a SIBLING of description — the doc's nested example is a bug.
    assert body["command"] == "deploy"
    assert body["description"]["default_value"] == "onboard"
    assert body["description"]["i18n"] == {"en_us": "onboard", "zh_cn": "部署"}
    assert body["icon"] == {"icon_key": "add-ai_outlined"}
    assert "command" not in slash._payload("x", PanelSpec("d", "i"),
                                           with_name=False)


def test_a_slash_prefixed_message_dispatches_like_a_bare_one():
    sent = []

    async def _send(_chat_id, text):
        sent.append(text)

    bot = SimpleNamespace(send=_send)
    asyncio.run(commands.dispatch(bot, chat_id="c", sender="ou_x",
                                  text="/definitely-not-a-command"))
    assert sent and "unknown command" in sent[0]
    sent.clear()
    asyncio.run(commands.dispatch(bot, chat_id="c", sender="ou_x", text="/help"))
    assert sent and "fleet bot" in sent[0]      # HELP banner, not "unknown"
