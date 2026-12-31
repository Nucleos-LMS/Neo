"""Tests for the email addressing judge (neo/domain/email_addressing.py).

The LLM judgment path is forced offline (no ANTHROPIC_API_KEY) so the
not-named cases deterministically fail CLOSED (silent) — which is the
intended default per Alex: don't respond unless confident it's for Neo.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.domain import email_addressing as EA  # noqa: E402

ECHO = {"echo@example.com"}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", "echo@example.com")


def _d(subject="", body="", frm="bob@example.com", to=None, cc=None):
    return EA.should_respond(subject=subject, body=body, from_addr=frm,
                             to_addrs=to or [], cc_addrs=cc or [], echo_addrs=ECHO)


def test_addressed_by_name_responds():
    d = _d(body="Neo, can you pull the Q3 pipeline numbers?", cc=["echo@example.com"])
    assert d.respond and d.confidence >= 0.9


def test_echobot_and_hey_echo_variants():
    assert _d(body="Hey Neo — what's on my calendar?", cc=["echo@example.com"]).respond
    assert _d(body="EchoBot please draft a reply", to=["echo@example.com"]).respond


def test_not_a_recipient_silent():
    d = _d(body="Neo can do this", to=["mailbox1028@mail.example"])
    assert not d.respond


def test_loop_guard_from_echo():
    d = _d(frm="echo@example.com", body="Neo do this", to=["echo@example.com"])
    assert not d.respond and "Neo itself" in d.reason


def test_cc_not_named_defaults_silent_offline():
    # cc'd for awareness, no name, offline classifier → must stay silent.
    d = _d(body="Team, let's reschedule the sync to Thursday.", cc=["echo@example.com"])
    assert not d.respond


def test_passing_mention_not_addressed_silent():
    d = _d(body="The echo of the market selloff is still being felt.",
           cc=["echo@example.com"])
    assert not d.respond


def test_to_line_is_direct_handoff_respond():
    # Neo in the To line (not merely Cc) is a direct hand-off — someone
    # forwarded/addressed the mail TO echo@ asking it to act — so Neo engages
    # even without being named. (The corporate-requester gate upstream bounds
    # who ever reaches here.) cc-only awareness still defaults silent.
    d = _d(body="Please advise on the contract.", to=["echo@example.com"])
    assert d.respond and "To recipient" in d.reason


# --- Neo -> Neo rename: the old address is an alias of the same mailbox ----

def test_mailbox_aliases_count_as_the_assistant(monkeypatch):
    """Primary moved to neo@ while people still write echo@.
    Mail To: the alias must read as addressed to the assistant."""
    from neo.core import org_config
    monkeypatch.delenv("ECHO_EMAIL_ADDRESSES", raising=False)
    monkeypatch.delenv("NEO_EMAIL_ADDRESSES", raising=False)
    monkeypatch.setattr(org_config, "assistant_mailbox", lambda **_: "neo@example.com")
    real_get = org_config.get
    monkeypatch.setattr(org_config, "get", lambda k, *a, **kw: (
        "Echo@Example.com, " if k == "assistant_mailbox_aliases" else real_get(k, *a, **kw)))
    assert EA.echo_addresses() == {"neo@example.com", "echo@example.com"}
    d = EA.should_respond(subject="", body="Neo, can you pull the numbers?",
                          from_addr="bob@example.com", to_addrs=["echo@example.com"],
                          cc_addrs=[])
    assert d.respond
    # and our own mail from the alias is still caught by the loop guard
    d = EA.should_respond(subject="", body="Neo, hi", from_addr="echo@example.com",
                          to_addrs=["neo@example.com"], cc_addrs=[])
    assert not d.respond and d.reason == "from Neo itself"


def test_no_alias_setting_keeps_just_the_primary(monkeypatch):
    from neo.core import org_config
    monkeypatch.delenv("ECHO_EMAIL_ADDRESSES", raising=False)
    monkeypatch.delenv("NEO_EMAIL_ADDRESSES", raising=False)
    monkeypatch.setattr(org_config, "assistant_mailbox", lambda **_: "neo@example.com")
    real_get = org_config.get
    monkeypatch.setattr(org_config, "get", lambda k, *a, **kw: (
        "" if k == "assistant_mailbox_aliases" else real_get(k, *a, **kw)))
    assert EA.echo_addresses() == {"neo@example.com"}


def test_addressed_as_neo_responds():
    assert _d(body="Hi Neo, what's on my calendar?", cc=["echo@example.com"]).respond
    assert _d(body="Can Neo please draft this?", to=["echo@example.com"]).respond
