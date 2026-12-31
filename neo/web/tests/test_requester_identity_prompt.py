"""The composed prompt must know WHO the requester is — and never call them by the original owner's name.

The failure: Neo addressed other members by the original owner's first name and
signed drafts with it. Root cause: the shared
core prompt was written in the single-user era — ``current_time_block``
stamped "for <owner>", ``SECURITY_POLICY`` opened "You are Neo operating from
<owner>'s Slack DM", ``PRE_PROVISIONED_IDENTITIES`` offered the owner's
personal OAuth tokens, and the echo@ email channel told EVERY non-owner reply
to use "<owner>'s voice ... sign off '<owner>'" — regardless of which user the turn belonged to.

These tests pin the fix: a known non-primary requester gets an identity block
naming THEM, loses the pre-provisioned-identities offer, gets their own
timezone on the clock header, and email replies to them sign as Neo. A
``user=None`` composition is treated as the primary (the user-less composers
are primary-only surfaces: the Slack DM bot, voice, triage), with neutral
wording: no deployment's prose names its primary.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.channels import email_channel  # noqa: E402
from neo.core import shared_prompts  # noqa: E402

MEMBER = {
    "email": "blair@example.com",
    "name": "Blair Example",
    "role": "member",
    "is_primary": False,
    "timezone": "America/New_York",
}
PRIMARY = {
    "email": "alex@example.com",
    "name": "Alex Example",
    "role": "owner",
    "is_primary": True,
}


_ROWS = [{"email": "alex@example.com", "token_file": "oauth_tokens.json",
          "primary": True}]


def _pin_profile(monkeypatch, profile):
    monkeypatch.setattr(
        shared_prompts, "_requester_profile", lambda user: dict(profile) if user else {}
    )


def test_member_prompt_names_the_requester_not_the_owner(monkeypatch):
    _pin_profile(monkeypatch, MEMBER)
    p = shared_prompts.build_core_prompt(surface="web", user="blair@example.com")
    assert "Blair Example <blair@example.com>" in p
    assert "THIS REQUESTER IS NOT THE PRIMARY USER" in p
    # The single-user persona line is gone for everyone.
    assert "operating from Avery's Slack DM" not in p


def test_member_prompt_does_not_offer_the_owners_identities(monkeypatch):
    _pin_profile(monkeypatch, MEMBER)
    # The org HAS identities (seeded rows); a member is told they are off limits.
    monkeypatch.setattr(shared_prompts, "_provisioned_rows", lambda: list(_ROWS))
    p = shared_prompts.build_core_prompt(surface="web", user="blair@example.com")
    assert "PRE-PROVISIONED IDENTITIES — NOT AVAILABLE IN THIS TASK" in p
    assert "CONNECT_CARD" in p


def test_primary_keeps_identities_and_no_not_primary_block(monkeypatch):
    _pin_profile(monkeypatch, PRIMARY)
    monkeypatch.setattr(shared_prompts, "_provisioned_rows", lambda: list(_ROWS))
    p = shared_prompts.build_core_prompt(surface="web", user="alex@example.com")
    assert shared_prompts.render_pre_provisioned(_ROWS) in p
    assert "THIS REQUESTER IS NOT THE PRIMARY USER" not in p
    assert "is the SUPER ADMIN and primary user" in p


def test_unknown_user_keeps_legacy_composition(monkeypatch):
    # The user-less composers (SLACK_PROMPT, triage) are
    # primary-only surfaces — no identity block, identities still offered.
    _pin_profile(monkeypatch, {})
    monkeypatch.setattr(shared_prompts, "_provisioned_rows", lambda: list(_ROWS))
    p = shared_prompts.build_core_prompt(surface="slack", user=None)
    assert "THIS TASK'S REQUESTER" not in p
    assert shared_prompts.render_pre_provisioned(_ROWS) in p


def test_time_block_uses_requester_zone_and_name(monkeypatch):
    _pin_profile(monkeypatch, MEMBER)
    block = shared_prompts.current_time_block(user="blair@example.com")
    assert "BLAIR IS ON America/New_York" in block
    assert "for Blair" in block
    assert "ZoneInfo(\"America/New_York\")" in block
    assert "for Avery" not in block


def test_time_block_without_a_requester_names_nobody():
    # No legacy "for Avery": the user-less clock is Pacific and neutral.
    block = shared_prompts.current_time_block()
    assert "THE USER IS ON America/Los_Angeles" in block
    assert "Avery" not in block


def test_time_block_survives_a_bad_stored_zone(monkeypatch):
    bad = dict(MEMBER, timezone="Not/AZone")
    _pin_profile(monkeypatch, bad)
    block = shared_prompts.current_time_block(user="blair@example.com")
    assert "America/Los_Angeles" in block  # fell back, did not raise


def _ctx(from_addr: str) -> email_channel.EmailContext:
    return email_channel.EmailContext(
        message_id="m1",
        conversation_id="c1",
        internet_message_id="<m1@x>",
        subject="hello",
        body="Can you send me the onboarding doc?",
        from_addr=from_addr,
        to_addrs=["neo@example.com"],
        cc_addrs=[],
        is_draft=False,
    )


def test_email_nonowner_reply_signs_as_assistant_not_owner(monkeypatch):
    monkeypatch.setattr(email_channel, "_requester_is_owner", lambda r: False)
    prompt = email_channel._build_prompt(_ctx("blair@example.com"), "blair@example.com")
    brand = email_channel._brand()
    assert f'then a blank line then "{brand}"' in prompt
    assert "Avery" not in prompt
    assert "NEVER sign as a person" in prompt


def test_email_owner_handoff_keeps_the_owners_voice(monkeypatch):
    monkeypatch.setattr(email_channel, "_requester_is_owner", lambda r: True)
    prompt = email_channel._build_prompt(_ctx("alex@example.com"), "alex@example.com")
    assert "in the requester's own voice" in prompt


def test_email_system_prompt_carries_the_requester(monkeypatch):
    seen = {}

    def fake_build(user=None, **kw):
        seen["user"] = user
        return "BASE"

    from neo.core import shared_prompts as sp

    monkeypatch.setattr(sp, "build_slack_prompt", fake_build)
    out = email_channel._append_system_prompt("blair@example.com")
    assert seen["user"] == "blair@example.com"
    assert "BASE" in out


def test_web_policy_is_requester_neutral():
    assert "Avery's own authenticated" not in shared_prompts.WEB_OUTPUT_POLICY
