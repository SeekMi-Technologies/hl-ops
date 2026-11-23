"""Self-serve registration in the fleet bot (#160) — no network, no Feishu, no SMTP.

FakeApi mirrors the landing store's compare-and-swap rules (stevin-landing
functions/_lib/signup.ts), so these tests exercise the same races the real one refuses.
"""
import asyncio
import re
import shutil
import smtplib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import cards, deploy_flow as deploy_mod, fleet_status, gitops, images, mailer, orggen
from bot import pgquery, signup_flow as flow_mod, slack_render
from bot.signup_api import ApiResult, SignupApi
from bot.state import RunState

ROOT = Path(__file__).resolve().parent.parent
OPS = "C0OPS"
TEAM = "T0TEAM"
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ fakes

class FakeApi:
    def __init__(self):
        self.rows = {}
        self.outbox = []
        self.acks = []
        self.slugs = None
        self.calls = []

    def add(self, sid="a1b2c3d4-0000", status="verified", **fields):
        row = {"id": sid, "status": status, "company": "Acme *Robotics*", "contact": "Lin",
               "email": "lin@acme.example", "slug_requested": "acmerobotics",
               "slug_final": None, "platform": "feishu", "team_size": "11-50",
               "use_case": "", "card_posted_at": None, "card_message_id": None,
               "decided_at": None, "welcome_sent_at": None, "idle_notified_at": None,
               "last_error": None}
        row.update(fields)
        self.rows[sid] = row
        return row

    async def work(self):
        return {"signups": [dict(r) for r in self.rows.values()
                            if r["status"] in ("verified", "provisioning", "failed", "active")],
                "outbox": list(self.outbox), "expired_cards": []}

    async def put_slugs(self, slugs):
        self.slugs = slugs
        return ApiResult(200, {"ok": True})

    async def ack(self, oid, ok, error=""):
        self.acks.append((oid, ok, error))
        return ApiResult(200, {"ok": True})

    async def purge(self):
        return ApiResult(200, {"ok": True})

    async def transition(self, sid, action, **f):
        self.calls.append((sid, action, f))
        row = self.rows.get(sid)
        if row is None:
            return ApiResult(404, {"error": "not_found"})
        s = row["status"]

        def cas(cond, **changes):
            if not cond:
                return ApiResult(409, {"error": "state_changed", "status": s})
            row.update(changes)
            return ApiResult(200, dict(row))

        if action == "card_posted":
            return cas(s == "verified" and not row["card_posted_at"],
                       card_message_id=f["message_id"], card_posted_at=iso(NOW))
        if action == "approve":
            return cas(s == "verified", status="provisioning", slug_final=f["slug"],
                       decided_at=iso(NOW))
        if action == "reject":
            return cas(s == "verified", status="rejected")
        if action == "failed":
            return cas(s == "provisioning", status="failed", last_error=f["error"])
        if action == "ready":
            return cas(s in ("provisioning", "failed"), status="active", org_url=f["org_url"])
        if action == "idle":
            return cas(s == "active" and not row["idle_notified_at"], idle_notified_at=iso(NOW))
        if action == "active_again":
            return cas(s == "active" and row["idle_notified_at"], idle_notified_at=None)
        if action == "reopen":
            return cas(s == "expired", status="verified", card_posted_at=None)
        return ApiResult(400, {"error": "action"})


class FakeChannel:
    def __init__(self):
        self.sent, self.cards, self.updates, self.private = [], [], [], []
        self._n = 0
        self.dm_ok = True

    async def send_private(self, user_id, text, preview=""):
        if self.dm_ok:
            self.private.append((user_id, text))
        return self.dm_ok

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return "om_text"

    async def send_card(self, chat_id, card):
        self._n += 1
        self.cards.append((chat_id, card))
        return slack_render.encode_ref(TEAM, chat_id, f"170000000{self._n}.000100")

    async def update_card(self, message_id, card):
        self.updates.append((message_id, card))


class FakeDeploy:
    def __init__(self):
        self.signup_hooks = None
        self.executed = []

    async def execute(self, action):
        self.executed.append(action)


class FakeMailer:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send(self, **kw):
        if self.fail:
            raise mailer.MailError("SMTP 421")
        self.sent.append(kw)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "bin").mkdir()
    for name in ("render.py", "hl-entry.sh"):  # render.py reads hl-entry.sh at import
        shutil.copy(ROOT / "bin" / name, tmp_path / "bin" / name)
    (tmp_path / "base.toml").write_text(
        '[fleet]\ndomain = "stevin.app"\npg_max_connections = 300\npg_reserved_connections = 30\n'
        '[env]\nHL_PG_POOL_MAX = "4"\nHL_MEM0_PG_MAX = "3"\n', encoding="utf-8")
    (tmp_path / "orgs" / "kuei").mkdir(parents=True)
    (tmp_path / "orgs" / "kuei" / "config.toml").write_text("[env]\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def env(repo, monkeypatch):
    async def noop(*_a, **_k):
        return None

    async def latest(_cfg):
        return "ghcr.io/x/hl:main-abc"

    healthy = {"value": True}
    owner = {"value": True}

    async def readyz(_url, timeout=5.0):
        return healthy["value"]

    async def owner_exists(_cfg, _org, _email):
        return owner["value"]

    monkeypatch.setattr(gitops, "refresh", noop)
    monkeypatch.setattr(images, "latest_main_tag", latest)
    monkeypatch.setattr(images, "verify_pullable", noop)
    monkeypatch.setattr(fleet_status, "readyz_ok", readyz)
    monkeypatch.setattr(pgquery, "owner_exists", owner_exists)

    cfg = SimpleNamespace(repo_dir=repo, ops_chat_id=OPS, slack_team_id=TEAM, dry_run=False,
                          signup_api_url="https://stevinhq.com")
    api, channel, deploy, mail = FakeApi(), FakeChannel(), FakeDeploy(), FakeMailer()
    flow = flow_mod.SignupFlow(cfg, channel, RunState(), deploy, api, mail, clock=lambda: 10**9)
    return SimpleNamespace(cfg=cfg, api=api, channel=channel, deploy=deploy, mail=mail,
                           flow=flow, healthy=healthy, owner=owner)


def run(coro):
    return asyncio.run(coro)


def texts(e):
    return [t for _, t in e.channel.sent]


# ------------------------------------------------------------------ poll

def test_tick_syncs_taken_slugs_with_orgs_and_reserved(env):
    run(env.flow.tick())
    slugs = {s["slug"]: s["reason"] for s in env.api.slugs}
    assert slugs["kuei"] == "org"
    assert slugs["api"] == "reserved" and slugs["hl-edge"] == "reserved"


def test_mail_is_sent_and_acknowledged(env):
    env.api.outbox = [{"id": "m1", "kind": "verify", "to": "lin@acme.example",
                       "subject": "Confirm", "text": "t", "html": "<p>t</p>", "attempts": 0}]
    run(env.flow.tick())
    assert env.mail.sent[0]["to"] == "lin@acme.example"
    assert env.api.acks == [("m1", True, "")]


def test_mail_failure_is_reported_back_and_ops_told_once_at_the_cap(env):
    env.flow.mailer = FakeMailer(fail=True)
    item = {"id": "m1", "kind": "welcome", "to": "lin@acme.example", "subject": "s",
            "text": "t", "html": "h", "attempts": 0}
    run(env.flow.send_mail([item]))
    assert env.api.acks == [("m1", False, "SMTP 421")]
    assert env.channel.sent == []
    run(env.flow.send_mail([{**item, "attempts": 7}]))
    run(env.flow.send_mail([{**item, "attempts": 7}]))
    assert len([t for t in texts(env) if "gave up" in t]) == 1


def test_review_card_posts_once_and_records_itself(env):
    env.api.add()
    run(env.flow.tick())
    run(env.flow.tick())
    assert len(env.channel.cards) == 1
    recorded = env.api.rows["a1b2c3d4-0000"]["card_message_id"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,100}", recorded), "what the landing store accepts"
    assert slack_render.decode_ref(recorded) == (TEAM, OPS, "1700000001.000100")
    card = env.channel.cards[0][1]
    body = card["elements"][0]["text"]
    assert "acmerobotics" in body and "https://acmerobotics.stevin.app" in body
    assert "Acme \\*Robotics\\*" in body, "markdown body: customer text is escaped"
    assert card["title"] == "New signup: Acme *Robotics*", "plain title: as typed"


def test_losing_the_card_race_retires_our_card(env):
    env.api.add(card_posted_at=None)
    real = env.api.transition

    async def racing(sid, action, **f):
        if action == "card_posted":
            return ApiResult(409, {"error": "state_changed", "status": "verified"})
        return await real(sid, action, **f)

    env.api.transition = racing
    run(env.flow.refresh())
    run(env.flow.post_new_cards())
    assert env.channel.updates and "Duplicate" in str(env.channel.updates[0][1])


def test_a_review_posted_before_the_move_is_listed_once_and_never_reposted(env):
    """A request whose card went to the previous chat keeps its place in the store: it
    is named in the ops channel for a typed decision, not given a second card, a fresh
    timestamp or a second chance at provisioning."""
    posted = iso(NOW - timedelta(hours=3))
    env.api.add(card_posted_at=posted, card_message_id="om_x100b4f0c1")
    env.api.add(sid="ffff0000-1111", company="Newco", slug_requested="newco")
    run(env.flow.tick())
    run(env.flow.tick())
    listed = [t for t in texts(env) if "no card in this channel" in t]
    assert len(listed) == 1 and "`a1b2c3d4`" in listed[0] and "ffff0000" not in listed[0]
    assert len(env.channel.cards) == 1, "only the new request gets a card"
    legacy = env.api.rows["a1b2c3d4-0000"]
    assert (legacy["card_posted_at"], legacy["card_message_id"]) == (posted, "om_x100b4f0c1")
    assert "decide by id" in env.flow.summary()
    run(env.flow.approve("a1b2c3d4-0000", "U0ALICE"))
    run(env.flow.approve("a1b2c3d4-0000", "U0BOB"))
    assert len(env.deploy.executed) == 1, "decided once, provisioned once"


def test_an_expired_review_from_before_the_move_is_not_sent_to_slack(env):
    run(env.flow.close_expired([{"id": "old", "card_message_id": "om_x100b4f0c1"},
                                {"id": "gone", "card_message_id": None}]))
    assert env.channel.updates == []
    ours = slack_render.encode_ref(TEAM, OPS, "1700000001.000100")
    run(env.flow.close_expired([{"id": "new", "card_message_id": ours}]))
    assert [m for m, _ in env.channel.updates] == [ours]


def test_card_warns_when_the_subdomain_is_already_an_org(env):
    env.api.add(slug_requested="kuei")
    run(env.flow.tick())
    assert "Approve with another" in str(env.channel.cards[0][1])


# ------------------------------------------------------------------ decisions

def test_approve_claims_then_deploys_with_the_customer_as_admin(env):
    env.api.add()
    run(env.flow.approve("a1b2c3d4-0000", "ou_op", message_id="om_card"))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "provisioning"
    action = env.deploy.executed[0]
    assert action.kind == "deploy" and action.holds_busy
    assert action.params == {"org": "acmerobotics", "admin_email": "lin@acme.example",
                             "github_repo": "", "image": "ghcr.io/x/hl:main-abc",
                             "chat_id": OPS, "signup_id": "a1b2c3d4-0000"}
    assert action.requester_id == "ou_op"
    first, last = str(env.channel.updates[0][1]), str(env.channel.updates[-1][1])
    assert "Checking" in first, "the tap is answered before the slow checks"
    assert "Approved" in last
    assert "a1b2c3d4-0000" not in env.flow.running


def test_approve_twice_deploys_once(env):
    env.api.add()

    async def both():
        await asyncio.gather(env.flow.approve("a1b2c3d4-0000", "ou_a"),
                             env.flow.approve("a1b2c3d4-0000", "ou_b"))

    run(both())
    assert len(env.deploy.executed) == 1
    assert any("not awaiting review" in t or "already" in t for t in texts(env))


def test_approve_precheck_failure_leaves_the_request_open(env):
    env.api.add(slug_requested="kuei")
    run(env.flow.approve("a1b2c3d4-0000", "ou_op"))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "verified"
    assert env.deploy.executed == []
    assert "already exists" in texts(env)[0]


def test_failed_precheck_on_a_card_puts_the_buttons_back(env):
    env.api.add(slug_requested="kuei")
    run(env.flow.approve("a1b2c3d4-0000", "ou_op", message_id="om_card"))
    first, last = env.channel.updates[0][1], env.channel.updates[-1][1]
    assert "Checking" in str(first)
    assert "Approve failed" in str(last) and "'Approve'" in str(last), "review card restored"
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "verified"


def test_tap_on_a_request_no_longer_open_closes_the_card(env):
    env.api.add(status="provisioning")
    run(env.flow.approve("a1b2c3d4-0000", "ou_op", message_id="om_card"))
    assert "Not awaiting review" in str(env.channel.updates[-1][1])
    assert env.deploy.executed == []


def test_approve_with_an_operator_slug(env):
    env.api.add(slug_requested="kuei")
    run(env.flow.approve("a1b2c3d4-0000", "ou_op", slug="kuei2"))
    assert env.deploy.executed[0].params["org"] == "kuei2"


def test_reject_queues_decline_through_the_store(env):
    env.api.add()
    run(env.flow.reject("a1b2c3d4-0000", "ou_op", message_id="om_card"))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "rejected"
    assert "Rejecting" in str(env.channel.updates[0][1]), "the tap is answered at once"
    assert "Rejected" in str(env.channel.updates[-1][1])
    run(env.flow.reject("a1b2c3d4-0000", "ou_op"))
    assert "already rejected" in texts(env)[-1] or "not_found" in texts(env)[-1]


# ------------------------------------------------------------------ outcome

def _provisioning(env, **fields):
    env.api.add(status="provisioning", slug_final="acmerobotics", decided_at=iso(NOW), **fields)
    run(env.flow.refresh())


def test_healthy_with_owner_marks_ready(env):
    _provisioning(env)
    run(env.flow.deploy_finished("a1b2c3d4-0000", "acmerobotics", True))
    row = env.api.rows["a1b2c3d4-0000"]
    assert row["status"] == "active" and row["org_url"] == "https://acmerobotics.stevin.app"
    assert "welcome email queued" in texts(env)[-1]


def test_missing_owner_fails_loudly_and_emails_nobody(env):
    _provisioning(env)
    env.owner["value"] = False
    run(env.flow.deploy_finished("a1b2c3d4-0000", "acmerobotics", True))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "failed"
    assert "no owner account" in texts(env)[-1]


def test_not_healthy_yet_is_left_for_reconcile(env):
    _provisioning(env)
    env.healthy["value"] = False
    run(env.flow.deploy_finished("a1b2c3d4-0000", "acmerobotics", True))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "provisioning"


def test_failed_deploy_is_recorded_and_ops_told_how_to_recover(env):
    _provisioning(env)
    run(env.flow.deploy_finished("a1b2c3d4-0000", "acmerobotics", False, "stage db: boom"))
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "failed"
    assert "retry acmerobotics" in texts(env)[-1]


def test_reconcile_finishes_a_manual_retry(env):
    _provisioning(env)
    env.api.rows["a1b2c3d4-0000"]["status"] = "failed"
    (env.cfg.repo_dir / "orgs" / "acmerobotics").mkdir()
    (env.cfg.repo_dir / "orgs" / "acmerobotics" / "config.toml").write_text("[env]\n")
    run(env.flow.refresh())
    run(env.flow.reconcile())
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "active"


def test_reconcile_skips_flows_in_flight_and_flags_stuck_ones(env):
    _provisioning(env)
    env.flow.state.busy_orgs.add("acmerobotics")
    run(env.flow.reconcile())
    assert env.api.calls == []
    env.flow.state.busy_orgs.clear()
    env.api.rows["a1b2c3d4-0000"]["decided_at"] = iso(datetime.now(timezone.utc) - timedelta(hours=1))
    run(env.flow.refresh())
    run(env.flow.reconcile())  # org dir missing → not healthy → stuck
    assert env.api.rows["a1b2c3d4-0000"]["status"] == "failed"
    assert "still not healthy" in texts(env)[-1]


# ------------------------------------------------------------------ idle

def _active(env, last, **fields):
    env.api.add(status="active", slug_final="acmerobotics", decided_at=iso(NOW - timedelta(days=60)),
                welcome_sent_at=iso(NOW - timedelta(days=60)), **fields)
    run(env.flow.refresh())

    async def last_activity(_cfg, _org):
        return last

    return last_activity


def test_idle_after_30_days_emails_once(env, monkeypatch):
    monkeypatch.setattr(pgquery, "last_activity", _active(env, NOW - timedelta(days=31)))
    run(env.flow.idle_check(now=NOW))
    assert env.api.calls[-1][1:] == ("idle", {"days": 31})
    assert "idle 31 days" in texts(env)[-1]
    run(env.flow.refresh())
    run(env.flow.idle_check(now=NOW))
    assert [c[1] for c in env.api.calls] == ["idle"], "notified already: no second email"


def test_recent_activity_is_not_idle_and_new_activity_resets(env, monkeypatch):
    monkeypatch.setattr(pgquery, "last_activity", _active(env, NOW - timedelta(days=3)))
    run(env.flow.idle_check(now=NOW))
    assert env.api.calls == []
    env.api.rows["a1b2c3d4-0000"]["idle_notified_at"] = iso(NOW - timedelta(days=10))
    run(env.flow.refresh())
    run(env.flow.idle_check(now=NOW))
    assert env.api.calls[-1][1] == "active_again"


def test_never_used_org_counts_from_its_welcome(env, monkeypatch):
    monkeypatch.setattr(pgquery, "last_activity", _active(env, None))
    run(env.flow.idle_check(now=NOW))
    assert env.api.calls[-1][1:] == ("idle", {"days": 60})


# ------------------------------------------------------------------ deploy_flow hooks

class Hooks:
    def __init__(self):
        self.finished = []

    def is_signup_org(self, org):
        return org == "acmerobotics"

    async def deploy_finished(self, sid, org, ok, error=""):
        self.finished.append((sid, org, ok, error))

    async def retry_finished(self, org):
        self.finished.append(("retry", org))


def _deploy_flow(repo, monkeypatch, channel):
    cfg = SimpleNamespace(repo_dir=repo, dry_run=False, age_key="k")
    commits = []

    async def refresh(_cfg):
        return None

    async def commit(_cfg, *, paths, message):
        commits.append(message)
        return "abc1234"

    async def run_ok(self, *a, **k):
        return SimpleNamespace(duration_s=1.0)

    async def ready(_url, timeout=5.0):
        return True

    monkeypatch.setattr(gitops, "refresh", refresh)
    monkeypatch.setattr(gitops, "commit_and_push", commit)
    monkeypatch.setattr(orggen, "generate", lambda **kw: orggen.GeneratedOrg(
        org=kw["org"], admin_email=kw["admin_email"], admin_password="SECRETpw123"))
    monkeypatch.setattr(deploy_mod.DeployFlow, "_run", run_ok)
    monkeypatch.setattr(fleet_status, "readyz_ok", ready)
    flow = deploy_mod.DeployFlow(cfg, channel, RunState(), metrics=None)
    flow.signup_hooks = Hooks()
    return flow, commits


def _action(**params):
    from bot.state import PendingAction
    return PendingAction(kind="deploy", requester_id="ou_op", holds_busy=True, params={
        "org": "acmerobotics", "admin_email": "lin@acme.example", "github_repo": "",
        "image": "img", "chat_id": OPS, **params})


def test_signup_deploy_never_dms_a_password_and_reports_success(repo, monkeypatch):
    channel = FakeChannel()
    flow, commits = _deploy_flow(repo, monkeypatch, channel)
    run(flow.execute(_action(signup_id="sid-1")))
    assert flow.signup_hooks.finished == [("sid-1", "acmerobotics", True, "")]
    assert not any("SECRETpw123" in t for _, t in channel.sent), "no password DM"
    assert "signup sid-1, approved by ou_op" in commits[0]
    assert "emailed code" in str(channel.cards[-1][1])


def test_operator_deploy_still_dms_the_password(repo, monkeypatch):
    channel = FakeChannel()
    flow, _ = _deploy_flow(repo, monkeypatch, channel)
    run(flow.execute(_action()))
    assert flow.signup_hooks.finished == []
    assert [u for u, t in channel.private if "SECRETpw123" in t] == ["ou_op"]
    assert "SECRETpw123" not in str(channel.sent) + str(channel.cards), "DM only"


def test_an_undelivered_password_is_reported_not_claimed(repo, monkeypatch):
    """A DM that fails must not read as success, and the password must not fall back
    to the channel: ops is told it was not delivered and how to recover."""
    channel = FakeChannel()
    channel.dm_ok = False
    flow, _ = _deploy_flow(repo, monkeypatch, channel)
    run(flow.execute(_action()))
    everything = str(channel.sent) + str(channel.cards) + str(channel.updates)
    assert "SECRETpw123" not in everything
    assert "NOT delivered" in str(channel.cards[-1][1])
    assert any("NOT delivered" in t and "retry acmerobotics" in t for _, t in channel.sent)


def test_crash_mid_deploy_reports_failure_for_a_signup(repo, monkeypatch):
    channel = FakeChannel()
    flow, _ = _deploy_flow(repo, monkeypatch, channel)

    async def boom(*_a, **_k):
        raise gitops.GitError("push rejected")

    monkeypatch.setattr(gitops, "commit_and_push", boom)
    with pytest.raises(gitops.GitError):
        run(flow.execute(_action(signup_id="sid-1")))
    assert flow.signup_hooks.finished[0][:3] == ("sid-1", "acmerobotics", False)
    assert "acmerobotics" not in flow.state.busy_orgs


# ------------------------------------------------------------------ pieces

def test_md_escape_neutralises_markdown_and_tags():
    out = cards.md_escape('**bold** [x](http://e) <at id=all></at>\nline')
    assert "<" not in out and ">" not in out and "\n" not in out
    assert "\\*\\*bold\\*\\*" in out and "\\[x\\]\\(" in out


def test_mail_headers_and_injection_guard():
    settings = mailer.SmtpSettings()
    msg = mailer.build_message(settings, "lin@acme.example", "Hi", "text", "<p>h</p>")
    assert msg["From"] == "Stevin <noreply@stevinhq.com>"
    assert msg["Reply-To"] == "support@stevinhq.com"
    assert msg["Message-ID"].endswith("@stevinhq.com>")
    with pytest.raises(mailer.MailError):
        mailer.build_message(settings, "a@b.co\r\nBcc: x@y.z", "Hi", "t", "h")


def test_dry_run_mailer_never_touches_credentials():
    def creds():
        raise AssertionError("credentials read in dry run")

    run(mailer.Mailer(mailer.SmtpSettings(), creds, dry_run=True).send(
        to="a@b.co", subject="s", text="t", html="h"))


def test_mailer_rereads_credentials_after_auth_failure(monkeypatch):
    loads = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            pass

        def login(self, user, pw):
            if pw == "old":
                raise smtplib.SMTPAuthenticationError(535, b"bad")

        def send_message(self, msg):
            return {}

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    m = mailer.Mailer(mailer.SmtpSettings(), lambda: loads.append(1) or ("u", "old" if len(loads) == 1 else "new"))
    with pytest.raises(mailer.MailError, match="auth"):
        run(m.send(to="a@b.co", subject="s", text="t", html="h"))
    run(m.send(to="a@b.co", subject="s", text="t", html="h"))
    assert len(loads) == 2


def test_psql_gets_values_as_variables_not_sql(monkeypatch):
    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self, data):
            seen["stdin"] = data.decode()
            return b"1\n", b""

    async def fake_exec(*args, **kw):
        seen["args"] = args
        return Proc()

    monkeypatch.setattr(pgquery.asyncio, "create_subprocess_exec", fake_exec)
    cfg = SimpleNamespace(pg_admin_url="postgres://admin:pw@pg:5432/postgres")
    evil = "x'; DROP TABLE person; --@e.co"
    assert run(pgquery.owner_exists(cfg, "acme", evil)) is True
    assert seen["args"][1] == "postgres://admin:pw@pg:5432/hl_acme"
    assert f"email={evil}" in seen["args"]
    assert evil not in seen["stdin"] and ":'email'" in seen["stdin"]


def test_api_client_sends_bearer_and_user_agent(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"signups": []}'

    def urlopen(req, timeout):
        seen["url"], seen["headers"] = req.full_url, dict(req.header_items())
        return Resp()

    monkeypatch.setattr("bot.signup_api.urllib.request.urlopen", urlopen)
    api = SignupApi("https://stevinhq.com/", "t" * 40)
    assert run(api.work()) == {"signups": []}
    assert seen["url"] == "https://stevinhq.com/api/ops/work"
    assert seen["headers"]["Authorization"] == "Bearer " + "t" * 40
    assert seen["headers"]["User-agent"] == "hl-fleetbot/1.0"
