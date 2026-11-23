"""The fleet bot on Slack: who may ask for what, from where, and what a tap can do.

The bot concentrates fleet powers, so the chat layer in front of it is load-bearing. These
pin the gates every entry point shares (workspace, operator, channel), that a mutation is
only reachable where peers can see it, that redelivered or repeated taps act once, and
that what the bot posts is escaped, bounded and rate-limit tolerant.
"""
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from bot import app as app_mod
from bot import cards, commands, config, slack_render
from bot.slack_channel import SlackCallError, SlackChannel
from bot.state import PendingAction

ROOT = Path(__file__).resolve().parent.parent
TEAM, OPS, OP, OP2, BOT = "T0TEAM", "C0OPS", "U0ALICE", "U0BOB", "U0BOT"
STRANGER = "U0MALLORY"
DM = {OP: "D0ALICE", OP2: "D0BOB"}


class FakeWeb:
    """Records Web API calls; replies like Slack would."""

    def __init__(self):
        self.calls, self.ephemeral, self.fail = [], [], {}
        self._ts = 1700000000

    async def call(self, method, **params):
        self.calls.append((method, params))
        queued = self.fail.get(method)
        if queued:
            raise queued.pop(0)
        if method == "auth.test":
            return {"ok": True, "team_id": TEAM, "user_id": BOT}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": DM[params["users"]], "is_im": True}}
        if method == "chat.postMessage":
            self._ts += 1
            return {"ok": True, "channel": params["channel"], "ts": f"{self._ts}.000100"}
        return {"ok": True}

    async def respond(self, response_url, text):
        self.ephemeral.append(text)

    def posts(self, channel=None):
        return [p for m, p in self.calls if m == "chat.postMessage"
                and channel in (None, p["channel"])]

    def updates(self):
        return [p for m, p in self.calls if m == "chat.update"]


def _cfg(tmp_path):
    return SimpleNamespace(
        slack_team_id=TEAM, ops_chat_id=OPS, allowed_user_ids=frozenset({OP, OP2}),
        signups_enabled=False, dry_run=True, repo_dir=tmp_path,
        metrics_path=tmp_path / "metrics.json")


@pytest.fixture
def bot(tmp_path, monkeypatch):
    web = FakeWeb()
    b = app_mod.FleetBot(_cfg(tmp_path), web)
    b.bot_user_id = BOT
    b.ran = []

    async def handler(_bot, chat_id, sender, args):
        b.ran.append((chat_id, sender, args))

    for name in ("deploy", "upgrade", "ls"):
        monkeypatch.setitem(commands.COMMANDS, name, commands.Command(
            name, handler, name, dm_ok=commands.COMMANDS[name].dm_ok))
    return b


def run(coro):
    return asyncio.run(coro)


_event_n = iter(range(10**6))


def mention(text, *, user=OP, channel=OPS, team=TEAM, **extra):
    n = next(_event_n)
    return {"team_id": team, "event_id": f"Ev{n}", "event": {
        "type": "app_mention", "user": user, "channel": channel,
        "text": f"<@{BOT}> {text}", "ts": f"17000{n}.0001", **extra}}


def dm(text, *, user=OP, channel=None, channel_type="im", **extra):
    n = next(_event_n)
    return {"team_id": TEAM, "event_id": f"Ev{n}", "event": {
        "type": "message", "user": user, "channel": channel or DM.get(user, "D0X"),
        "channel_type": channel_type, "text": text, "ts": f"17000{n}.0002", **extra}}


def slash(text, *, user=OP, channel=OPS, team=TEAM):
    return {"command": "/fleet", "text": text, "team_id": team, "user_id": user,
            "channel_id": channel, "trigger_id": f"trig{next(_event_n)}",
            "response_url": "https://hooks.slack.com/commands/x"}


def tap(action, *, user=OP, channel=OPS, team=TEAM, ts="1700000001.000100", trigger=None):
    return {"type": "block_actions", "team": {"id": team},
            "user": {"id": user, "team_id": team}, "channel": {"id": channel},
            "message": {"ts": ts}, "trigger_id": trigger or f"trig{next(_event_n)}",
            "response_url": "https://hooks.slack.com/actions/x",
            "actions": [{"action_id": "fb_approve_0", "value": json.dumps(action)}]}


# ------------------------------------------------------------------ registry parity

READS = {"help", "ls", "list", "status", "stats", "logs", "history", "schema", "backups",
         "signups"}
MUTATIONS = {"deploy", "retry", "redeploy", "upgrade", "rehearse", "backup", "restore",
             "delete", "signup"}


def test_the_registry_and_its_dm_split_survived_the_move():
    assert set(commands.COMMANDS) == READS | MUTATIONS
    assert {n for n, c in commands.COMMANDS.items() if c.dm_ok} == READS
    assert commands.COMMANDS["list"] is commands.COMMANDS["ls"]


def test_destructive_requests_are_typed_never_tapped():
    for card in (cards.delete_warning(org="acme", footprint_md="- everything"),
                 cards.restore_warning(org="acme", dump="/b/acme-1.dump",
                                       taken_at="today", size="1 MB")):
        blocks, _ = slack_render.render_card(card)
        assert not [b for b in blocks if b["type"] == "actions"]
        assert "confirm" in str(blocks)


# ------------------------------------------------------------------ message gates

def test_an_operator_mention_in_the_ops_channel_runs(bot):
    run(bot.handle("events_api", mention("deploy acme <mailto:a@b.co|a@b.co>")))
    assert bot.ran == [(OPS, OP, ["acme", "a@b.co"])]


@pytest.mark.parametrize("payload", [
    mention("deploy acme a@b.co", team="T0OTHER"),
    mention("deploy acme a@b.co", user=STRANGER),
    mention("deploy acme a@b.co", channel="C0RANDOM"),
    mention("deploy acme a@b.co", user_team="T0OTHER"),
    {**mention("deploy acme a@b.co"), "is_ext_shared_channel": True},
    mention("deploy acme a@b.co", bot_id="B1"),
    mention("deploy acme a@b.co", user=BOT),
    mention("deploy acme a@b.co", edited={"ts": "1"}),
    mention("deploy acme a@b.co", subtype="message_changed"),
    dm("deploy acme a@b.co"),
    dm("ls", user=STRANGER),
    dm("ls", channel="G0GROUP", channel_type="mpim"),
    dm("ls", channel="C0RANDOM", channel_type="channel"),
])
def test_wrong_workspace_user_channel_or_author_runs_nothing(bot, payload):
    run(bot.handle("events_api", payload))
    assert bot.ran == []


def test_a_denial_says_why_but_never_to_another_workspace(bot):
    run(bot.handle("events_api", mention("ls", user=STRANGER)))
    assert "allowlist" in bot.web.posts(OPS)[-1]["text"]
    run(bot.handle("events_api", mention("ls", team="T0OTHER")))
    assert len(bot.web.posts()) == 1


def test_reads_work_in_the_operators_dm_and_mutations_do_not(bot):
    run(bot.handle("events_api", dm("ls")))
    assert bot.ran == [(DM[OP], OP, [])]
    run(bot.handle("events_api", dm("upgrade all")))
    assert len(bot.ran) == 1
    assert "ops channel" in bot.web.posts(DM[OP])[-1]["text"]


def test_only_the_bots_own_leading_mention_is_a_command(bot):
    n = next(_event_n)
    run(bot.handle("events_api", {"team_id": TEAM, "event_id": f"Ev{n}", "event": {
        "type": "app_mention", "user": OP, "channel": OPS, "ts": "1.1",
        "text": f"ask <@{BOT}> to deploy acme a@b.co"}}))
    assert bot.ran == []
    run(bot.handle("events_api", mention(f"deploy <@{OP2}> a@b.co")))
    assert bot.ran[-1][2] == [f"<@{OP2}>", "a@b.co"], "other mentions are left as sent"


def test_a_redelivered_event_runs_once(bot):
    payload = mention("ls")
    run(bot.handle("events_api", payload))
    run(bot.handle("events_api", payload))
    run(bot.handle("events_api", {**payload, "event_id": "EvOther"}))  # same message
    assert len(bot.ran) == 1


# ------------------------------------------------------------------ slash command

def test_a_slash_mutation_is_announced_with_its_author_before_it_runs(bot):
    """Who and which command — never what was typed after it. A password pasted into
    the wrong box looks exactly like a slug, so no argument is repeated to the channel
    before the command has validated it."""
    run(bot.handle("slash_commands", slash("deploy acme a@b.co hunter2")))
    announced = bot.web.posts(OPS)[0]["text"]
    assert f"<@{OP}>" in announced and "`/fleet deploy …`" in announced
    assert "hunter2" not in str(bot.web.posts()) and "acme" not in str(bot.web.posts())
    assert bot.ran == [(OPS, OP, ["acme", "a@b.co", "hunter2"])]


@pytest.mark.parametrize("typed,shown", [
    ("upgrade all anyway", "upgrade all anyway"),
    ("delete acme confirm", "delete … confirm"),
    ("restore acme acme-1.dump confirm", "restore … confirm"),
    ("signup approve a1b2c3d4 newslug", "signup approve …"),
    ("/LS", "ls"),
    ("nonsense s3cret", ""),
])
def test_only_fixed_vocabulary_is_ever_repeated(typed, shown):
    assert commands.audit_text(typed) == shown


@pytest.mark.parametrize("deliver", ["slash", "mention"])
def test_an_ampersand_in_an_address_arrives_as_typed(bot, deliver):
    """`&reg` must not become ®: only Slack's own three escapes are undone."""
    if deliver == "slash":
        run(bot.handle("slash_commands", slash("deploy acme sales&regional@example.com")))
    else:
        run(bot.handle("events_api", mention(
            "deploy acme <mailto:sales&amp;regional@example.com|sales&amp;regional@example.com>")))
    assert bot.ran[-1][2] == ["acme", "sales&regional@example.com"]


def test_a_slash_mutation_that_cannot_be_announced_does_not_run(bot):
    bot.web.fail["chat.postMessage"] = [SlackCallError("not_in_channel")]
    run(bot.handle("slash_commands", slash("upgrade all")))
    assert bot.ran == [] and "nothing was run" in bot.web.ephemeral[-1]


@pytest.mark.parametrize("payload,why", [
    (slash("ls", team="T0OTHER"), "workspace"),
    (slash("ls", user=STRANGER), "allowlist"),
    (slash("ls", channel="C0RANDOM"), "ops channel"),
    (slash("ls", channel=DM[OP2]), "ops channel"),          # somebody else's DM
    (slash("upgrade all", channel=DM[OP]), "fleet mutation"),
])
def test_slash_is_denied_privately_outside_its_two_places(bot, payload, why):
    run(bot.handle("slash_commands", payload))
    assert bot.ran == [] and why in bot.web.ephemeral[-1]
    assert bot.web.posts() == [], "a denial is never posted to a channel"


def test_a_slash_read_in_the_bots_dm_answers_there(bot):
    run(bot.handle("slash_commands", slash("ls", channel=DM[OP])))
    assert bot.ran == [(DM[OP], OP, [])]


# ------------------------------------------------------------------ taps

def _pending(bot, **kw):
    action = PendingAction(kind="redeploy", requester_id=OP, holds_busy=True,
                           params={"org": "acme", "image": "i", "chat_id": OPS}, **kw)
    bot.state.busy_orgs.add("acme")
    executed = []

    async def execute(a):
        executed.append(a)
        bot.state.busy_orgs.discard("acme")

    bot.deploy_flow.execute = execute
    token = bot.state.add_pending(action)
    return {"fb": "confirm", "decision": "approve", "token": token}, executed


@pytest.mark.parametrize("kw", [
    {"user": STRANGER}, {"team": "T0OTHER"}, {"channel": "C0RANDOM"}, {"channel": DM[OP]},
])
def test_an_unauthorized_tap_neither_runs_nor_burns_the_confirm(bot, kw):
    value, executed = _pending(bot)
    run(bot.handle("interactive", tap(value, **kw)))
    assert executed == [] and bot.web.ephemeral, "denied privately"
    run(bot.handle("interactive", tap(value, user=OP2)))
    assert len(executed) == 1, "the operator's confirm still works afterwards"
    assert executed[0].audit == f"{OP}, confirmed by {OP2}"


def test_double_taps_and_redeliveries_execute_once(bot):
    value, executed = _pending(bot)
    first = tap(value, trigger="same")
    run(bot.handle("interactive", first))
    run(bot.handle("interactive", first))          # Slack redelivery: dropped outright
    assert len(bot.web.updates()) == 1, "the running card is not overwritten as expired"
    run(bot.handle("interactive", tap(value)))     # a second, separate click
    assert len(executed) == 1
    assert "expired or was already handled" in str(bot.web.updates()[-1])


def test_a_confirm_from_before_a_restart_is_dead(bot, tmp_path):
    value, _ = _pending(bot)
    fresh = app_mod.FleetBot(_cfg(tmp_path), bot.web)
    ran = []
    fresh.deploy_flow.execute = lambda a: ran.append(a)
    run(fresh.handle("interactive", tap(value)))
    assert ran == [] and "re-run the command" in str(bot.web.updates()[-1])


def test_cancel_changes_nothing_and_names_who_cancelled(bot):
    value, executed = _pending(bot)
    run(bot.handle("interactive", tap({**value, "decision": "reject"}, user=OP2)))
    assert executed == [] and "acme" not in bot.state.busy_orgs
    assert f"cancelled by <@{OP2}>" in str(bot.web.updates()[-1])


# ------------------------------------------------------------------ rendering

def test_customer_and_log_text_cannot_mention_link_or_format():
    hostile = "<!channel> <@U0BOSS> <https://evil.example|click> *x* `y` &amp;"
    body = slack_render.to_mrkdwn(f"**Company:** {cards.md_escape(hostile)}")
    assert body.startswith("*Company:* ")
    assert "<" not in body and "`" not in body and "*x*" not in body
    logs = slack_render.to_mrkdwn(cards.fence(f"boom {hostile} ``` tail"))
    assert "<" not in logs.replace("&lt;", "") and logs.count("```") == 2
    assert slack_render.to_mrkdwn(f"by {cards.mention(OP)}") == f"by <@{OP}>"
    assert "<@" not in slack_render.to_mrkdwn(cards.md_escape(cards.mention(OP)))


def test_only_urls_the_bot_vouches_for_are_links():
    """An applicant's URL in a review card is text an operator can read, not a link
    they can click by reflex. The org's own console still is one."""
    row = {"id": "a1b2c3d4-0000", "company": "Acme", "contact": "Lin",
           "email": "lin@acme.example", "slug_requested": "acme", "platform": "feishu",
           "team_size": "11-50", "use_case": "see https://evil.example/login now"}
    forged = {**row, "company": cards.link("https://evil.example")}
    for r in (row, forged):
        blocks, _ = slack_render.render_card(cards.signup_review(
            row=r, console="https://acme.stevin.app", capacity="fits"))
        texts = [b["text"] for b in blocks if b["type"] == "section"]
        texts += [e for b in blocks if b["type"] == "context" for e in b["elements"]]
        assert texts and all(t["verbatim"] is True for t in texts), "no auto-linking"
        body = " ".join(t["text"] for t in texts)
        assert "<https://acme.stevin.app>" in body
        assert "<https://evil" not in body and "evil.example" in body


def test_the_text_fallback_carries_the_card_not_just_its_title():
    """Screen readers and notifications get `text` instead of the blocks."""
    _, warning = slack_render.render_card(cards.restore_warning(
        org="acme", dump="/b/acme-1.dump", taken_at="today", size="1 MB"))
    assert "discarded" in warning and "restore acme acme-1.dump confirm" in warning
    rows = [SimpleNamespace(org=f"org{i}", tag="main-abc", channel="main", healthy=True,
                            update_available=False, services={"core": "1/1"})
            for i in range(14)]
    _, ls = slack_render.render_card(cards.fleet_ls(
        rows=rows, shared=[], latest_tag="main-abc", warnings=[]))
    assert all(f"org{i}" in ls for i in range(14)) and "1/1" in ls
    _, confirm = slack_render.render_card(
        cards.confirm_action(title="Redeploy: acme", body_md="x", token="tok"))
    assert "Buttons: Confirm, Cancel" in confirm and "tok" not in confirm


def test_a_large_report_stays_inside_slacks_limits():
    report = SimpleNamespace(events=["e"], warnings=["w"],
                             tail="\n".join(f"line {i} <b>&" + "x" * 150 for i in range(400)))
    blocks, fallback = slack_render.render_card(
        cards.org_logs(org="acme", service="core", lines=400, report=report))
    assert len(blocks) <= 50 and len(fallback) <= 4000
    assert "line 399" in fallback, "a long report's fallback keeps its end"
    for block in blocks:
        if block["type"] == "section":
            text = block["text"]["text"]
            assert len(text) <= 3000 and text.count("```") % 2 == 0, "fences stay balanced"
    assert "line 399" in str(blocks), "the end of the log is what matters"


def test_buttons_round_trip_their_action():
    blocks, _ = slack_render.render_card(
        cards.confirm_action(title="Redeploy: acme", body_md="x", token="tok"))
    buttons = [b for b in blocks if b["type"] == "actions"][0]["elements"]
    assert len({b["action_id"] for b in buttons}) == 2
    assert json.loads(buttons[0]["value"]) == {
        "fb": "confirm", "decision": "approve", "token": "tok"}
    assert blocks[0]["text"]["text"].startswith("🟠"), "tone shows without a colour bar"


def test_inbound_text_is_what_the_operator_typed():
    text, led = slack_render.normalize_inbound(
        f"<@{BOT}> deploy acme <mailto:a@b.co|a@b.co> "
        "<http://ghcr.io/x/y:main-1|ghcr.io/x/y:main-1> a&amp;b", BOT)
    assert (text, led) == ("deploy acme a@b.co ghcr.io/x/y:main-1 a&b", True)
    assert slack_render.normalize_inbound(f"hi <@{BOT}> ls", BOT) == (f"hi <@{BOT}> ls", False)


# ------------------------------------------------------------------ message refs

LANDING_CARD_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")  # stevin-landing _lib/signup.ts


def test_a_card_reference_fits_the_signup_store_and_round_trips():
    ref = slack_render.encode_ref("T0123456789AB", "C0123456789AB", "1795422809.123456")
    assert LANDING_CARD_ID.fullmatch(ref)
    assert slack_render.decode_ref(ref) == ("T0123456789AB", "C0123456789AB",
                                            "1795422809.123456")


@pytest.mark.parametrize("legacy", ["om_x100b4f0c1", "", None, "s1_T1_C1_17.1", "s2_T1_C1_1-1"])
def test_a_feishu_card_id_is_never_sent_to_slack(bot, legacy):
    assert slack_render.decode_ref(legacy) is None
    run(bot.update_card(legacy, cards.decided(title="t", approved=True, status="s")))
    assert bot.web.calls == []


def test_a_card_from_another_workspace_is_not_updated(bot):
    ref = slack_render.encode_ref("T0OTHER", OPS, "1.1")
    run(bot.update_card(ref, cards.decided(title="t", approved=True, status="s")))
    assert bot.web.calls == []


# ------------------------------------------------------------------ delivery

def _channel(tmp_path):
    web, naps = FakeWeb(), []

    async def nap(seconds):
        naps.append(seconds)

    return SlackChannel(_cfg(tmp_path), web, sleep=nap), web, naps


def test_a_rate_limit_is_waited_out_as_slack_asks(tmp_path):
    channel, web, naps = _channel(tmp_path)
    web.fail["chat.postMessage"] = [SlackCallError("ratelimited", retry_after=7)]
    assert run(channel.send(OPS, "hello")) is not None
    assert naps == [7] and len(web.posts()) == 2


def test_progress_edits_coalesce_and_the_final_state_wins(tmp_path):
    channel, web, _ = _channel(tmp_path)
    ref = slack_render.encode_ref(TEAM, OPS, "1.1")

    async def burst():
        web.fail["chat.update"] = [SlackCallError("ratelimited", retry_after=1)]
        edits = [channel.update_card(ref, cards.progress(
            title="t", done=[], current=f"stage{i}")) for i in range(20)]
        await asyncio.gather(*edits)
        await channel.update_card(ref, cards.decided(title="t", approved=True, status="FINAL"))

    run(burst())
    assert len(web.updates()) < 10, "twenty edits did not become twenty API calls"
    assert "FINAL" in str(web.updates()[-1])


def test_a_failed_edit_does_not_strand_the_final_card_behind_it(tmp_path):
    """The final card (and its Retry button) can queue while a progress edit is in
    flight. If that edit fails, the newer one must still be sent."""
    channel, web, _ = _channel(tmp_path)
    ref = slack_render.encode_ref(TEAM, OPS, "1.1")
    release = asyncio.Event()
    real = web.call

    async def call(method, **params):
        if method == "chat.update" and not release.is_set():
            await release.wait()
            raise SlackCallError("ConnectionResetError")
        return await real(method, **params)

    async def scenario():
        web.call = call
        progress = asyncio.ensure_future(channel.update_card(
            ref, cards.progress(title="t", done=[], current="deploy")))
        await asyncio.sleep(0)
        final = asyncio.ensure_future(channel.update_card(ref, cards.failure(
            title="t", stage="deploy", log_tail="boom", token="tok")))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(progress, final)

    run(scenario())
    assert "Retry" in str(web.updates()[-1]) and not channel._latest


def test_a_card_that_cannot_be_updated_does_not_fail_the_operation(tmp_path):
    channel, web, _ = _channel(tmp_path)
    web.fail["chat.update"] = [SlackCallError("message_not_found")]
    ref = slack_render.encode_ref(TEAM, OPS, "1.1")
    run(channel.update_card(ref, cards.decided(title="t", approved=True, status="s")))
    web.fail["chat.postMessage"] = [SlackCallError("channel_not_found")]
    assert run(channel.send(OPS, "x")) is None


def test_private_delivery_reaches_only_an_operators_own_dm(tmp_path):
    channel, web, _ = _channel(tmp_path)
    assert run(channel.send_private(OP, "password: `s3cret`")) is True
    assert [p["channel"] for p in web.posts()] == [DM[OP]]
    assert "s3cret" not in web.posts()[0]["text"], "notification previews carry no secret"
    assert "s3cret" in str(web.posts()[0]["blocks"])
    assert run(channel.send_private(STRANGER, "password: `s3cret`")) is False
    DM[OP2], keep = "G0GROUPDM", DM[OP2]
    try:
        assert run(channel.send_private(OP2, "password: `s3cret`")) is False
    finally:
        DM[OP2] = keep
    web.fail["conversations.open"] = [SlackCallError("cannot_dm_bot")]
    channel._dm_channels.clear()
    assert run(channel.send_private(OP, "password: `s3cret`")) is False
    assert len(web.posts()) == 1, "nothing was posted anywhere else"


# ------------------------------------------------------------------ startup

def test_the_bot_refuses_a_token_from_another_workspace(bot):
    bot.cfg.slack_team_id = "T0ELSEWHERE"
    with pytest.raises(SystemExit, match="refusing to start"):
        run(bot.verify_identity())


@pytest.mark.parametrize("env,secrets", [
    ({"FLEETBOT_SLACK_TEAM_ID": ""}, {}),
    ({"FLEETBOT_OPS_CHANNEL_ID": ""}, {}),
    ({"FLEETBOT_ALLOWED_USER_IDS": ""}, {}),
    ({"FLEETBOT_SLACK_TEAM_ID": "seekmi"}, {}),
    ({"FLEETBOT_OPS_CHANNEL_ID": "#fleet-ops"}, {}),
    ({"FLEETBOT_OPS_CHANNEL_ID": "D0ALICE"}, {}),
    ({"FLEETBOT_ALLOWED_USER_IDS": "U0ALICE,@bob"}, {}),
    ({}, {"fleetbot_slack_bot_token": None}),
    ({}, {"fleetbot_slack_app_token": "xoxb-wrong-kind"}),
])
def test_config_fails_closed_on_missing_or_misshapen_slack_settings(
        monkeypatch, tmp_path, env, secrets):
    good = {"fleetbot_slack_bot_token": "xoxb-1", "fleetbot_slack_app_token": "xapp-1",
            "fleetbot_pg_admin_url": "postgres://x", "fleetbot_age_key": "k",
            "fleetbot_ghcr_token": "t"}
    for name, value in good.items():
        (tmp_path / name).write_text(value)
    monkeypatch.setattr(config, "SECRETS_DIR", tmp_path)
    monkeypatch.setenv("FLEETBOT_REPO_DIR", str(tmp_path / "repo"))
    monkeypatch.setenv("FLEETBOT_SLACK_TEAM_ID", TEAM)
    monkeypatch.setenv("FLEETBOT_OPS_CHANNEL_ID", OPS)
    monkeypatch.setenv("FLEETBOT_ALLOWED_USER_IDS", f"{OP}, {OP2}")
    cfg = config.load()
    assert (cfg.slack_team_id, cfg.ops_chat_id, cfg.allowed_user_ids) == (
        TEAM, OPS, frozenset({OP, OP2}))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name, value in secrets.items():
        if value is None:
            (tmp_path / name).unlink()
        else:
            (tmp_path / name).write_text(value)
    with pytest.raises(SystemExit):
        config.load()


def test_the_manifest_asks_for_exactly_what_the_bot_uses():
    manifest = yaml.safe_load((ROOT / "bot/slack-manifest.yml").read_text())
    assert sorted(manifest["oauth_config"]["scopes"]["bot"]) == [
        "app_mentions:read", "chat:write", "commands", "im:history", "im:write"]
    assert "user" not in manifest["oauth_config"]["scopes"]
    settings = manifest["settings"]
    assert settings["socket_mode_enabled"] and settings["interactivity"]["is_enabled"]
    assert settings["event_subscriptions"]["bot_events"] == ["app_mention", "message.im"]
    assert [c["command"] for c in manifest["features"]["slash_commands"]] == [
        app_mod.SLASH_COMMAND]
    home = manifest["features"]["app_home"]
    assert home["messages_tab_enabled"] and not home["messages_tab_read_only_enabled"]
    stack = yaml.safe_load((ROOT / "bot/stack.yml").read_text())
    service = stack["services"]["bot"]
    assert {"fleetbot_slack_bot_token", "fleetbot_slack_app_token"} <= {
        s if isinstance(s, str) else s["source"] for s in service["secrets"]}
    assert "ports" not in service, "Socket Mode: the manager takes no inbound traffic"
