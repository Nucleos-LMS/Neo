"""echo@ is NOT on the Cc of a drafted email unless the user asked for it.

Alex: "Can we make it so Neo's drafted emails don't CC Neo by
default ... or make that a personal setting." Every draft path used to append
echo@example.com unconditionally so Neo's inbound monitoring would follow the
thread; the cost was a bot address on human threads nobody asked to widen.

Covers all three places that decided this:
  - storage: the ``email_cc_echo`` per-user setting (default False, bool-clean)
  - email_addressing.cc_echo_enabled: the one read, via store AND via sqlite
  - email_channel: the parked reply-all / forwarded draft's Cc
  - shared_prompts: the model is told which rule applies for THIS user
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest


from neo.domain import email_addressing as EA  # noqa: E402
from neo.channels import email_channel as EC  # noqa: E402
from neo.core import shared_prompts as SP  # noqa: E402

ALEX = "alex@example.com"
ECHO_ADDR = "echo@example.com"


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def _set(store, email, value):
    store.set_user_settings(email, {"email_cc_echo": value}, now=int(time.time()))


# ---- the setting itself ----------------------------------------------------

def test_setting_defaults_off_and_round_trips(store):
    assert store.get_user_settings(ALEX)["email_cc_echo"] is False
    _set(store, ALEX, True)
    assert store.get_user_settings(ALEX)["email_cc_echo"] is True
    # Bool-clean: a JSON 1 from the API lands as True, not as 1.
    store.set_user_settings(ALEX, {"email_cc_echo": 1}, now=1)
    assert store.get_user_settings(ALEX)["email_cc_echo"] is True
    _set(store, ALEX, False)
    assert store.get_user_settings(ALEX)["email_cc_echo"] is False


# ---- the single read ------------------------------------------------------

def test_cc_echo_enabled_via_store(store):
    assert EA.cc_echo_enabled(ALEX, store=store) is False
    _set(store, ALEX, True)
    assert EA.cc_echo_enabled(ALEX, store=store) is True
    # Per USER, not global: a teammate who didn't opt in still gets no Cc.
    assert EA.cc_echo_enabled("blair@example.com", store=store) is False
    assert EA.cc_echo_enabled(None, store=store) is False


def test_cc_echo_enabled_via_sqlite(store, tmp_path, monkeypatch):
    """The prompt path has no Store — it reads state.db read-only."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    assert EA.cc_echo_enabled(ALEX) is False
    _set(store, ALEX, True)
    assert EA.cc_echo_enabled(ALEX) is True
    # A missing db is not an error, and it never means "add the Cc".
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "nope.db"))
    assert EA.cc_echo_enabled(ALEX) is False


# ---- the drafted email ----------------------------------------------------

def _ctx(**kw):
    base = dict(
        message_id="m1", conversation_id="conv-1", internet_message_id="<m1@x>",
        subject="Doc index", body="Neo, can you reply to Member_f?",
        from_addr=ALEX, to_addrs=[ECHO_ADDR, "member_f@agency.example"],
        cc_addrs=["member_g@agency.example"], is_draft=False,
    )
    base.update(kw)
    return EC.EmailContext(**base)


def _draft_cc(store, tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", ECHO_ADDR)
    monkeypatch.setenv("ECHO_MAILBOX", ECHO_ADDR)
    monkeypatch.setattr(EC, "WORKSPACE_BASE", tmp_path / "ws")
    tn = EC._route_web_confirmation(
        _ctx(), store=store, requester_email=ALEX, draft_body="Here you go.",
    )
    for row in store.list_vulcan_messages(tn):
        if row.get("kind") == "draft":
            meta = json.loads(row.get("draft_meta_json") or "{}")
            return [a.lower() for a in (meta.get("cc") or [])]
    raise AssertionError("no draft card was parked")


def test_drafted_reply_has_no_echo_cc_by_default(store, tmp_path, monkeypatch):
    cc = _draft_cc(store, tmp_path, monkeypatch)
    assert ECHO_ADDR not in cc


def test_drafted_reply_keeps_echo_cc_when_user_opts_in(store, tmp_path, monkeypatch):
    _set(store, ALEX, True)
    cc = _draft_cc(store, tmp_path, monkeypatch)
    assert ECHO_ADDR in cc


# ---- what the model is told ------------------------------------------------

def test_prompt_carries_the_users_cc_rule(store, tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    off = SP.mcp_tool_access(ALEX)
    assert "DO NOT CC NEO" in off and "KEEP NEO ON CC" not in off
    _set(store, ALEX, True)
    on = SP.mcp_tool_access(ALEX)
    assert "KEEP NEO ON CC" in on and "DO NOT CC NEO" not in on
    # The sentinel is an implementation detail; it must never reach the model.
    for text in (off, on, SP.MCP_TOOL_ACCESS, SP.SLACK_PROMPT):
        assert "<<ECHO_CC_RULE>>" not in text
