"""An untapped confirm card must stop blocking its org once it expires.

Observed 2026-10-21: `upgrade acme` posted a card, nobody tapped for 16 minutes, the late
tap said "expired" — and every later `upgrade acme` answered "a flow for acme is already
in flight" until the bot was restarted. `take_pending` popped the expired action without
freeing busy_orgs, and the flows checked busy_orgs without sweeping first.

The sweep may free only what a card itself claimed (`holds_busy`): a failure-path Retry
card claims nothing, so its expiry must never unlock a flow that is running right now.
"""
from bot import state as state_mod
from bot.state import PendingAction, RunState


def _expired(holds_busy: bool = True, **params) -> PendingAction:
    a = PendingAction(kind="upgrade", params=params, requester_open_id="ou_x",
                      holds_busy=holds_busy)
    a.created -= state_mod.PENDING_TTL_S + 1
    return a


def test_late_tap_on_expired_card_frees_the_org():
    st = RunState()
    st.busy_orgs.add("acme")
    token = st.add_pending(_expired(orgs=["acme"], org="acme"))
    assert st.take_pending(token) is None
    assert not st.is_busy("acme")


def test_is_busy_sweeps_without_a_tap():
    st = RunState()
    st.busy_orgs.add("acme")
    st.add_pending(_expired(org="acme"))
    assert not st.is_busy("acme")


def test_is_busy_true_while_card_is_live():
    st = RunState()
    st.busy_orgs.add("acme")
    st.add_pending(PendingAction(kind="upgrade", params={"org": "acme"},
                                 requester_open_id="ou_x", holds_busy=True))
    assert st.is_busy("acme")


def test_expired_upgrade_all_card_frees_every_org():
    st = RunState()
    st.busy_orgs.update({"acme", "steve"})
    st.add_pending(_expired(orgs=["acme", "steve"], org="acme,steve"))
    assert not st.is_busy("acme") and not st.is_busy("steve")


def test_expired_retry_card_never_frees_a_live_flow():
    """A failure-path Retry card claimed nothing. When it expires while a later
    `redeploy acme` is executing, acme must stay busy — or a duplicate flow gets in."""
    st = RunState()
    st.add_pending(_expired(holds_busy=False, org="acme"))  # left by a failed deploy
    st.busy_orgs.add("acme")                                  # redeploy now executing
    assert st.is_busy("acme")


def test_cancel_releases_only_what_the_card_claimed():
    st = RunState()
    st.busy_orgs.add("acme")
    retry = PendingAction(kind="retry", params={"org": "acme"}, requester_open_id="")
    st.release(retry)
    assert "acme" in st.busy_orgs
    owned = PendingAction(kind="redeploy", params={"org": "acme"},
                          requester_open_id="ou_x", holds_busy=True)
    st.release(owned)
    assert "acme" not in st.busy_orgs
