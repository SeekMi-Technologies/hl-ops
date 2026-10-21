"""An untapped confirm card must stop blocking its org once it expires.

Observed 2026-10-21: `upgrade acme` posted a card, nobody tapped for 16 minutes, the late
tap said "expired" — and every later `upgrade acme` answered "a flow for acme is already
in flight" until the bot was restarted. `take_pending` popped the expired action without
freeing busy_orgs, and the flows checked busy_orgs without sweeping first.
"""
from bot import state as state_mod
from bot.state import PendingAction, RunState


def _expired(**params) -> PendingAction:
    a = PendingAction(kind="upgrade", params=params, requester_open_id="ou_x")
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
                                 requester_open_id="ou_x"))
    assert st.is_busy("acme")
