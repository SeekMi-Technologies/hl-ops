"""The bot half: what an operator is told before they confirm, and what they must type.

Ops happens in the ops chat, so a safeguard that only exists in the scripts is one nobody
sees. Two things are under test here. The upgrade confirm card has to stop promising a
safe rolling update for a release that is not one — its old footer ("rolls start-first …
swarm rolls back to the old task") is actively false for a migration the old image cannot
survive. And `restore` has to cost a typed slug, like `delete`, because it discards every
write made since the dump.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import cards, commands, gitops, images, provisioner, schema_flow, upgrade_flow
from bot.state import RunState

ROOT = Path(__file__).resolve().parent.parent


class FakeChannel:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.cards: list[dict] = []

    async def send(self, _chat_id, text):
        self.texts.append(text)
        return "m1"

    async def send_card(self, _chat_id, card):
        self.cards.append(card)
        return "c1"

    async def update_card(self, _message_id, card):
        self.cards.append(card)


class FakeMetrics:
    def __init__(self) -> None:
        self.records = []

    def record(self, rec):
        self.records.append(rec)


def _has_action(card: dict) -> bool:
    """Does this card carry a tappable action? Buttons namespace theirs `{"fb": ...}`."""
    if isinstance(card, dict):
        return "fb" in card or any(_has_action(v) for v in card.values())
    if isinstance(card, list):
        return any(_has_action(v) for v in card)
    return False


def _card_text(card: dict) -> str:
    """Every string in a built card, flattened — the assertions care about what an
    operator READS, not which element it landed in."""
    out = []

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            out.append(node)

    walk(card)
    return "\n".join(out)


@pytest.fixture
def flow(monkeypatch, tmp_path):
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    channel = FakeChannel()
    state = RunState()
    monkeypatch.setattr(gitops, "refresh", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(gitops, "list_orgs", lambda _d: ["alpha", "beta"])
    monkeypatch.setattr(gitops, "image_channel", lambda _d, _o: "main")

    async def _latest(_cfg):
        return "ghcr.io/x/hidden-layer:main-new"

    async def _pullable(_cfg, _image):
        return None

    async def _current(_org):
        return "ghcr.io/x/hidden-layer:main-old"

    monkeypatch.setattr(images, "latest_main_tag", _latest)
    monkeypatch.setattr(images, "verify_pullable", _pullable)
    monkeypatch.setattr(images, "current_image", _current)
    return upgrade_flow.UpgradeFlow(cfg, channel, state, FakeMetrics()), channel, state


def _with_schema(monkeypatch, **fields):
    async def _inspect(_cfg, _org, _image=""):
        return {"era": "current", "applied": "adb1", "pending": "0",
                "downtime": "0", "head": "c8c0", "ahead": "", **fields}

    monkeypatch.setattr(provisioner, "inspect_org", _inspect)


def test_a_downtime_release_says_so_before_anyone_confirms(flow, monkeypatch):
    """The card an operator taps has to describe the deploy they are actually authorizing:
    an outage, no rollback, and no way back except forward or a restore."""
    upgrade, channel, _ = flow
    _with_schema(monkeypatch, pending="8", downtime="1")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="alpha"))
    text = _card_text(channel.cards[-1])
    assert "DOWNTIME" in text
    assert "8 pending" in text
    assert "scaled to ZERO" in text
    assert "auto-rollback is DISABLED" in text
    assert "start-first" not in text


def test_an_ordinary_release_keeps_the_old_promise(flow, monkeypatch):
    """The common case must not be dressed up as dangerous — an operator who sees a
    downtime warning on every deploy stops reading them."""
    upgrade, channel, _ = flow
    _with_schema(monkeypatch, pending="2", downtime="0")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="alpha"))
    text = _card_text(channel.cards[-1])
    assert "start-first" in text
    assert "DOWNTIME" not in text
    assert "2 pending · rolling, no downtime" in text


def test_upgrade_all_refuses_a_downtime_release_and_names_the_way_through(flow, monkeypatch):
    """Fourteen sequential outages behind one tap is not a fleet operation. The refusal
    has to hand over the actual rollout — rehearse, then one org — or it is just a wall."""
    upgrade, channel, state = flow
    _with_schema(monkeypatch, pending="8", downtime="1")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="all"))
    assert not channel.cards, "no confirm card may be offered"
    message = channel.texts[-1]
    assert "Not doing `upgrade all`" in message
    assert "rehearse alpha" in message
    assert "upgrade all anyway" in message
    assert not state.pending, "nothing may be armed"


def test_upgrade_all_anyway_is_the_deliberate_override(flow, monkeypatch):
    """The operator who has read the refusal and means it still gets through — the point
    is a considered decision, not a locked door."""
    upgrade, channel, state = flow
    _with_schema(monkeypatch, pending="8", downtime="1")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="all", force=True))
    assert channel.cards, "the confirm card should be offered"
    assert state.pending


def test_a_store_ahead_of_the_baseline_blocks_the_upgrade(flow, monkeypatch):
    """#557: deploying over it converges nothing and hides the drift behind a green run."""
    upgrade, channel, state = flow
    _with_schema(monkeypatch, pending="8", downtime="0", ahead="automations,automation_drafts")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="alpha"))
    assert not channel.cards
    assert "AHEAD of the baseline" in channel.texts[-1]
    assert not state.pending


def test_a_boot_ddl_image_blocks_the_upgrade(flow, monkeypatch):
    """Its boot still writes schema, so one restart after a rename resurrects the renamed
    table. #558 calls this the thing to check before the rollout starts."""
    upgrade, channel, _ = flow
    _with_schema(monkeypatch, era="boot-ddl")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="alpha"))
    assert not channel.cards
    assert "pre-cutover image" in channel.texts[-1]


def test_an_uninspectable_org_degrades_the_card_instead_of_killing_the_plan(flow, monkeypatch):
    """A flaky read must not be able to block the fleet: deploy.sh re-plans and re-checks
    per org before it migrates, so the card is advisory here, not the gate."""
    upgrade, channel, _ = flow
    _with_schema(monkeypatch, era="unreadable")
    asyncio.run(upgrade.request(chat_id="c", requester="ou_1", target="alpha"))
    assert channel.cards, "the confirm card should still be offered"
    assert "could not read this org's schema state" in _card_text(channel.cards[-1])


# ------------------------------------------------------------------ restore ceremony


@pytest.fixture
def restore_rig(monkeypatch, tmp_path):
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    channel = FakeChannel()
    state = RunState()
    monkeypatch.setattr(gitops, "refresh", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(gitops, "list_orgs", lambda _d: ["alpha"])
    backups = tmp_path / "backups" / "alpha"
    backups.mkdir(parents=True)
    dump = backups / "20260901T101500Z-c8c0.dump"
    dump.write_text("PGDMP", encoding="utf-8")
    monkeypatch.setattr(schema_flow, "BACKUP_DIR", tmp_path / "backups")
    return schema_flow.SchemaFlow(cfg, channel, state, FakeMetrics()), channel, state, dump


def test_arming_a_restore_mutates_nothing_and_offers_no_button(restore_rig, monkeypatch):
    """Same ceremony as `delete`: a card with buttons is a card someone can brush."""
    flow, channel, state, dump = restore_rig
    called = []
    monkeypatch.setattr(provisioner, "restore",
                        lambda *a, **k: called.append(a) or asyncio.sleep(0))
    asyncio.run(flow.request_restore(chat_id="c", requester="ou_1", org="alpha",
                                     dump_id=dump.name))
    assert not called
    card = channel.cards[-1]
    assert not _has_action(card), "a restore must not be reachable by tapping"
    text = _card_text(card)
    assert "discarded" in text
    assert f"restore alpha {dump.name} confirm" in text
    assert ("restore", "alpha") in state.armed


def test_confirming_a_restore_runs_it_once(restore_rig, monkeypatch):
    flow, channel, _state, dump = restore_rig
    runs = []

    async def _restore(_cfg, org, dump_path, on_stage):
        runs.append((org, dump_path))
        on_stage("restore")
        return ""

    monkeypatch.setattr(provisioner, "restore", _restore)
    asyncio.run(flow.request_restore(chat_id="c", requester="ou_1", org="alpha",
                                     dump_id=dump.name))
    asyncio.run(flow.confirm_restore(chat_id="c", org="alpha", dump_id=dump.name))
    assert runs == [("alpha", str(dump))]
    # Single-use: the arm is consumed, so a second confirm cannot re-run it.
    asyncio.run(flow.confirm_restore(chat_id="c", org="alpha", dump_id=dump.name))
    assert len(runs) == 1
    assert "no armed restore" in channel.texts[-1]


def test_confirming_a_different_dump_than_the_armed_one_is_refused(restore_rig, monkeypatch):
    """The warning card names a timestamp and says what is lost after it. Confirming a
    DIFFERENT dump would silently restore to a moment nobody was shown."""
    flow, channel, _state, dump = restore_rig
    monkeypatch.setattr(provisioner, "restore", lambda *a, **k: pytest.fail("must not run"))
    asyncio.run(flow.request_restore(chat_id="c", requester="ou_1", org="alpha",
                                     dump_id=dump.name))
    asyncio.run(flow.confirm_restore(chat_id="c", org="alpha", dump_id="20250101T000000Z-x.dump"))
    assert "armed dump is" in channel.texts[-1]


def test_an_unknown_dump_lists_what_there_is(restore_rig):
    flow, channel, _, dump = restore_rig
    asyncio.run(flow.request_restore(chat_id="c", requester="ou_1", org="alpha",
                                     dump_id="nope.dump"))
    assert "no dump" in channel.texts[-1]
    assert dump.name in channel.texts[-1]


# ------------------------------------------------------------------ registry + config


def test_only_the_read_only_schema_commands_work_in_a_dm():
    """Mutations stay in the ops chat so they are peer-visible; reads do not need to be."""
    assert commands.COMMANDS["schema"].dm_ok
    assert commands.COMMANDS["backups"].dm_ok
    for name in ("backup", "restore", "rehearse"):
        assert not commands.COMMANDS[name].dm_ok, name


def test_refactor_follows_its_own_branch_line():
    """It runs org/refactor builds, and said `main` in config — so a fleet `upgrade all`
    would have rolled a branch-line org BACKWARDS onto the shared image."""
    assert gitops.image_channel(ROOT, "refactor") == "org"
    assert gitops.image_channel(ROOT, "sandbox") == "org"
    assert gitops.image_channel(ROOT, "gingiris") == "main"


def test_a_failure_card_after_a_committed_migration_carries_the_restore_line():
    """The moment the dump exists for. Nobody should have to go hunting for a path under
    a failed deploy."""
    card = cards.failure(title="Upgrade stopped at alpha", stage="smoke",
                         log_tail="boom", token=None,
                         restore_hint="restore alpha 20260901T101500Z-c8c0.dump")
    text = _card_text(card)
    assert "migration already committed" in text
    assert "restore alpha 20260901T101500Z-c8c0.dump" in text
    assert "nothing to roll back" not in text


def test_an_ordinary_failure_card_is_unchanged():
    text = _card_text(cards.failure(title="t", stage="deploy", log_tail="boom", token=None))
    assert "nothing to roll back" in text
    assert "migration already committed" not in text


# ------------------------------------------------------------------ rehearsal verdicts


@pytest.fixture
def rehearse_rig(monkeypatch, tmp_path):
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    channel = FakeChannel()
    monkeypatch.setattr(gitops, "refresh", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(gitops, "list_orgs", lambda _d: ["alpha"])
    return schema_flow.SchemaFlow(cfg, channel, RunState(), FakeMetrics()), channel


def _rehearsal_card(rig, monkeypatch, *, raises=None, out=""):
    flow, channel = rig

    async def _rehearse(_cfg, _org, _image, on_stage):
        on_stage("compare")
        if raises is not None:
            raise provisioner.ProvisionError("compare", raises)
        return out

    monkeypatch.setattr(provisioner, "rehearse", _rehearse)
    asyncio.run(flow.rehearse(chat_id="c", requester="ou_1", org="alpha",
                              image="ghcr.io/x/hidden-layer:main-new"))
    return _card_text(channel.cards[-1])


def test_a_clean_rehearsal_reads_as_clean(rehearse_rig, monkeypatch):
    text = _rehearsal_card(rehearse_rig, monkeypatch, out="IDENTICAL — same shape.")
    assert "Rehearsal clean" in text


def test_a_differing_rehearsal_is_the_finding_not_a_malfunction(rehearse_rig, monkeypatch):
    """db-rehearse.sh exits non-zero to report a difference — that IS its output."""
    text = _rehearsal_card(rehearse_rig, monkeypatch,
                           raises="DIFFERENT — this org would NOT land on the clean shape")
    assert "Rehearsal DIFFERS" in text
    assert "converges nothing" in text


def test_a_broken_rehearsal_must_not_masquerade_as_a_finding(rehearse_rig, monkeypatch):
    """The dangerous confusion. A rehearsal that died before comparing anything says
    NOTHING about the org — reporting it as 'differs' sends someone to investigate a
    database that was never examined, and reporting it as clean is worse."""
    text = _rehearsal_card(rehearse_rig, monkeypatch,
                           raises="pg_restore: error: could not connect")
    assert "did not finish" in text
    assert "says NOTHING about the org" in text
    assert "DIFFERS" not in text


# --------------------------------------------------- asking with a candidate image


def test_the_card_asks_the_candidate_image_not_the_running_one(monkeypatch, tmp_path):
    """`db-check` and `db-plan` live in the IMAGE. An org still on an older tag cannot
    answer for itself — and the survey and the upgrade card both exist to be consulted
    BEFORE that tag is rolled anywhere. So the new image is passed as the probe (arg 3)
    while the running image is left for db-inspect to resolve (arg 2, blank): passing the
    candidate as the running image would report every org as already up to date.

    Without this the check would be unusable until every org had taken the very upgrade
    it is supposed to gate."""
    seen = {}

    async def _run(_cfg, argv, _on_stage, **_kw):
        seen["argv"] = argv
        return "era=current\npending=8\ndowntime=1\nahead="

    monkeypatch.setattr(provisioner, "ghcr_login", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(provisioner, "_run_script", _run)
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    fields = asyncio.run(provisioner.inspect_org(cfg, "alpha", "ghcr.io/x/hl:main-new"))
    assert seen["argv"][-3:] == ["alpha", "", "ghcr.io/x/hl:main-new"]
    assert fields["downtime"] == "1"


def test_the_survey_passes_the_candidate_image_through(monkeypatch, tmp_path):
    seen = {}

    async def _run(_cfg, argv, _on_stage, **_kw):
        seen["argv"] = argv
        return "ORG IMAGE"

    monkeypatch.setattr(provisioner, "ghcr_login", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(provisioner, "_run_script", _run)
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    asyncio.run(provisioner.survey(cfg, "all", "ghcr.io/x/hl:main-new"))
    assert seen["argv"][-2:] == ["all", "ghcr.io/x/hl:main-new"]
    asyncio.run(provisioner.survey(cfg, "all"))
    assert seen["argv"][-1] == "all", "no probe image must mean no trailing empty arg"


def test_schema_surveys_with_the_newest_image_by_default(monkeypatch, tmp_path):
    """An operator running `schema all` should not have to know that the answers come
    from an image, let alone name one."""
    seen = {}

    async def _survey(_cfg, target, probe=""):
        seen["target"], seen["probe"] = target, probe
        return "ORG IMAGE"

    async def _latest(_cfg):
        return "ghcr.io/x/hidden-layer:main-new"

    monkeypatch.setattr(gitops, "refresh", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(gitops, "list_orgs", lambda _d: ["alpha"])
    monkeypatch.setattr(images, "latest_main_tag", _latest)
    monkeypatch.setattr(provisioner, "survey", _survey)
    channel = FakeChannel()
    flow = schema_flow.SchemaFlow(SimpleNamespace(repo_dir=tmp_path, dry_run=False),
                                  channel, RunState(), FakeMetrics())
    asyncio.run(flow.survey(chat_id="c", target="all"))
    assert seen == {"target": "all", "probe": "ghcr.io/x/hidden-layer:main-new"}


def test_a_survey_still_runs_when_there_is_no_candidate_image(monkeypatch, tmp_path):
    """GHCR being unreachable degrades the answers; it must not remove the command."""
    seen = {}

    async def _survey(_cfg, target, probe=""):
        seen["probe"] = probe
        return "ORG IMAGE"

    async def _latest(_cfg):
        raise images.ImageError("ghcr unreachable")

    monkeypatch.setattr(gitops, "refresh", lambda _cfg: asyncio.sleep(0))
    monkeypatch.setattr(gitops, "list_orgs", lambda _d: ["alpha"])
    monkeypatch.setattr(images, "latest_main_tag", _latest)
    monkeypatch.setattr(provisioner, "survey", _survey)
    flow = schema_flow.SchemaFlow(SimpleNamespace(repo_dir=tmp_path, dry_run=False),
                                  FakeChannel(), RunState(), FakeMetrics())
    asyncio.run(flow.survey(chat_id="c", target="all"))
    assert seen["probe"] == ""


# ------------------------------------------------ the registry login these paths need


@pytest.mark.parametrize("call", ["survey", "inspect_org", "backup", "restore"])
def test_every_path_that_may_pull_an_org_image_logs_in_first(monkeypatch, tmp_path, call):
    """`schema all` came back "could not read" for 13 of 15 orgs, and the reason was not
    the database: the bot container had no GHCR credentials, so every `docker run` of a
    private org image failed `unauthorized`. Only the two orgs whose image happened to be
    on the host already answered.

    Any path that renders an org's spec runs that org's image, and the render is how
    HL_PG_* is derived — so read-only commands need the login just as much as a deploy
    does. Cheap and idempotent, so the fix is to always do it."""
    order = []

    async def _login(_cfg):
        order.append("login")

    async def _run(_cfg, _argv, _on_stage, **_kw):
        order.append("run")
        return "era=current"

    monkeypatch.setattr(provisioner, "ghcr_login", _login)
    monkeypatch.setattr(provisioner, "_run_script", _run)
    cfg = SimpleNamespace(repo_dir=tmp_path, dry_run=False)
    args = {
        "survey": (cfg, "all"),
        "inspect_org": (cfg, "alpha"),
        "backup": (cfg, "alpha", lambda _s: None),
        "restore": (cfg, "alpha", "/dump", lambda _s: None),
    }[call]
    asyncio.run(getattr(provisioner, call)(*args))
    assert order[:2] == ["login", "run"], f"{call}: {order}"


def test_deprovision_hands_the_node_ssh_settings_to_slack_release(tmp_path, monkeypatch):
    """_run_script builds a closed env; bin/slack-release.sh needs the bot's node ssh user,
    key and pins, or it reaches the worker as the wrong user and the app stays installed."""
    seen = {}

    async def _exec(*_argv, env, **_kw):
        seen.update(env)
        raise RuntimeError("stop")

    monkeypatch.setattr(provisioner.asyncio, "create_subprocess_exec", _exec)
    cfg = SimpleNamespace(
        repo_dir=tmp_path, dry_run=False, age_key="k", pg_admin_url="pg", pg_host="h",
        pg_port="5432", contabo_env={}, node_ssh_user="root",
        node_ssh_key_path=tmp_path / "key", node_known_hosts_path=tmp_path / "known")
    with pytest.raises(RuntimeError):
        asyncio.run(provisioner.deprovision(cfg, "alpha", lambda _s: None))
    assert seen["FLEETBOT_NODE_SSH_USER"] == "root"
    assert seen["HL_NODE_SSH_KEY"] == str(tmp_path / "key")
    assert seen["FLEETBOT_NODE_KNOWN_HOSTS"] == str(tmp_path / "known")
