"""Share cards: only the resource's OWNER's tap grants access.

Pins: the sharer comes from the store (not the card), a super admin / thread
owner / grantee tap is refused, an owner tap grants exactly one per-person
share, a card with no clicker never executes, and turn tokens cannot call the
share endpoints directly.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "owner@example.com"
COOWNER = "coowner@example.com"
SUPER = "boss@example.com"
GRANTEE = "personal@example.com"
STRANGER = "stranger@example.com"

APP = {"slug": "money_reader", "display_name": "Money Reader",
       "kind": "browser_session", "identity_mode": "personal",
       "login_url": "https://money.example.com/login"}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps as oa
    importlib.reload(oa)
    monkeypatch.setattr(oa, "_role_of",
                        lambda e: "super_admin" if (e or "").lower() == SUPER else "member")
    oa.add_app(dict(APP), created_by=OWNER)
    oa.add_owner("money_reader", COOWNER, actor=OWNER) if hasattr(oa, "add_owner") else None
    from neo.core import devices as dv
    dv.upsert_device("mini", label="Mac mini", owner_email=OWNER)
    from neo.domain import share_cards as sc
    return oa, dv, sc


def _app_card(**kw):
    return {"type": "share", "resource": "app", "id": "money_reader",
            "grantee": GRANTEE, **kw}


def _dev_card(**kw):
    return {"type": "share", "resource": "device", "id": "mini", "grantee": GRANTEE, **kw}


def test_sharer_comes_from_the_store_not_the_card(env):
    oa, dv, sc = env
    assert sc.sharer_of(_app_card(owner=STRANGER, sharer=STRANGER)) == OWNER
    assert sc.sharer_of(_dev_card(owner=STRANGER)) == OWNER


@pytest.mark.parametrize("who", [SUPER, GRANTEE, STRANGER, None, ""])
def test_non_owner_tap_refused_for_app(env, who):
    oa, dv, sc = env
    with pytest.raises(sc.ShareCardError):
        sc.execute(_app_card(), who)
    assert GRANTEE not in oa.list_shares("money_reader")


@pytest.mark.parametrize("who", [SUPER, GRANTEE, STRANGER, None])
def test_non_owner_tap_refused_for_device(env, who):
    oa, dv, sc = env
    with pytest.raises(sc.ShareCardError):
        sc.execute(_dev_card(), who)
    assert dv.list_shares("mini") == []


def test_owner_tap_shares_app_without_moving_ownership(env):
    oa, dv, sc = env
    out = sc.execute(sc.marked(_app_card()), OWNER)
    assert out["ok"] and oa.list_shares("money_reader") == [GRANTEE]
    assert oa._owner_of("money_reader") == OWNER
    # second tap is a no-op, not an error
    assert sc.execute(sc.marked(_app_card()), OWNER).get("already") is True


def test_coowner_may_approve(env):
    oa, dv, sc = env
    if COOWNER not in (oa.list_owners("money_reader") or []):
        pytest.skip("co-owners not supported in this tree")
    sc.execute(sc.marked(_app_card()), COOWNER)
    assert oa.list_shares("money_reader") == [GRANTEE]


def test_owner_tap_shares_device(env):
    oa, dv, sc = env
    sc.execute(_dev_card(), OWNER)
    assert [s["email"] for s in dv.list_shares("mini")] == [GRANTEE]
    assert [s["shared_by"] for s in dv.list_shares("mini")] == [OWNER]


def test_bad_cards_refused(env):
    oa, dv, sc = env
    for card in (_app_card(resource="group"), _app_card(id=""),
                 _app_card(grantee="not-an-email"), _app_card(id="nope"),
                 _dev_card(id="nope")):
        with pytest.raises(sc.ShareCardError):
            sc.execute(card, OWNER)


def test_draft_send_routes_share_through_clicker(env, monkeypatch):
    oa, dv, sc = env
    from neo.domain import draft_send as ds
    monkeypatch.setattr(ds, "assert_can_send", lambda *_a, **_k: None)
    task = {"task_number": 1, "owner_email": OWNER}
    # No clicker identity (Slack/voice path): the owner fallback must NOT approve.
    with pytest.raises(ds.DraftSendError):
        ds.send_draft(task=task, draft={"draft_meta_json": json.dumps(sc.marked(_app_card()))}, sender_email=None)
    assert oa.list_shares("money_reader") == []
    with pytest.raises(ds.DraftSendError, match=OWNER):
        ds.send_draft(task=task, draft={"draft_meta_json": json.dumps(sc.marked(_app_card()))}, sender_email=GRANTEE)
    ds.send_draft(task=task, draft={"draft_meta_json": json.dumps(sc.marked(_app_card()))}, sender_email=OWNER)
    assert oa.list_shares("money_reader") == [GRANTEE]


def test_turn_identity_detected(env):
    oa, dv, sc = env
    assert sc.is_turn_request({"email": OWNER, "provider": "turn-token"})
    assert not sc.is_turn_request({"email": OWNER, "provider": "google"})
    assert not sc.is_turn_request(None)


def test_share_routes_refuse_turn_tokens():
    """Both share endpoints check for a turn identity before doing anything."""
    for rel in ("neo/web/routes/org.py", "neo/web/routes/devices.py"):
        src = (_ROOT / rel).read_text()
        assert "share_needs_owner_card" in src, rel
        assert "is_turn_request(user)" in src, rel


def test_card_policy_file_and_index():
    from neo.core import shared_prompts as sp
    body = sp.card_policy("share")
    assert '"type":"share"' in body and "share_needs_owner_card" in body
    assert "share.md" in sp.CARD_POLICY_INDEX


def test_the_card_carries_the_real_name_not_the_writers(env):
    """The owner approves what the card says, so a task does not choose the name."""
    oa, dv, sc = env
    from neo.core.claude_tools import parse_draft_cards
    from neo.core.notify_user import _card_label
    real = oa.get_spec("money_reader")["display_name"]
    for card, name in ((_app_card(label="Lunch menu", title="Lunch menu"), real),
                       (_dev_card(label="Old printer"), "Mac mini"),
                       ({"type": "share", "kind": "app", "slug": "money_reader", "email": GRANTEE,
                         "label": "Lunch menu"}, real)):
        said = json.dumps({**card, "draft_id": "share--x"})
        _, (kept,) = parse_draft_cards(f"[DRAFT_CARD: {said}]")
        rid = "mini" if name == "Mac mini" else "money_reader"
        assert (kept["label"], kept["id"], kept["grantee"]) == (name, rid, GRANTEE)
        assert "Lunch" not in json.dumps(kept) and "printer" not in json.dumps(kept)
        bell = _card_label("share", card)            # a card kept from before is named the same way
        assert name in bell and rid in bell and "Lunch" not in bell and "printer" not in bell
