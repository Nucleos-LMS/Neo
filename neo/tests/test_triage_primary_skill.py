"""The primary user's triage prompt comes from the org skill, never a literal.

triage.py used to carry one org's whole procedure (its owner's name, voice,
CC list) as ``PROMPT``. It now reads the global org skill ``triage-primary``;
with no such skill (a fresh deployment) the primary pass runs the neutral,
READ-ONLY member prompt instead of anybody else's procedure.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.domain import triage  # noqa: E402


def _fake_skills(monkeypatch, row):
    from neo.core import org_skills
    monkeypatch.setattr(org_skills, "get_skill", lambda name, scope="global": row)
    monkeypatch.setattr(triage, "_unread_recent_for", lambda e, lb: [])


def test_no_literal_org_prompt_left_in_module():
    assert not hasattr(triage, "PROMPT")


def test_configured_skill_body_is_the_prompt(monkeypatch):
    _fake_skills(monkeypatch, {"enabled": True, "body": "Triage for Alex Example."})
    assert triage._primary_triage_prompt("alex@example.com") == "Triage for Alex Example."


@pytest.mark.parametrize("row", [None, {"enabled": False, "body": "x"}, {"enabled": True, "body": "  "}])
def test_missing_or_disabled_skill_falls_back_to_neutral_read_only(monkeypatch, row):
    _fake_skills(monkeypatch, row)
    out = triage._primary_triage_prompt("alex@example.com")
    assert "alex@example.com" in out
    assert "READ-ONLY" in out


def test_unreadable_skills_table_does_not_stop_triage(monkeypatch):
    from neo.core import org_skills

    def boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(org_skills, "get_skill", boom)
    monkeypatch.setattr(triage, "_unread_recent_for", lambda e, lb: [])
    assert "READ-ONLY" in triage._primary_triage_prompt("alex@example.com")


def test_primary_email_env_then_config(monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "Alex@Example.com")
    assert triage._primary_email() == "alex@example.com"
    monkeypatch.delenv("ECHO_PRIMARY_USER")
    from neo.domain import org_people
    monkeypatch.setattr(org_people, "primary_email", lambda **k: "")
    assert triage._primary_email() == ""


def test_tenant_domain_never_guesses(monkeypatch):
    from neo.domain import org_people
    monkeypatch.delenv("TRIAGE_TENANT_DOMAIN", raising=False)
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.setattr(org_people, "setting", lambda k, d="", **kw: "")
    monkeypatch.setattr(org_people, "primary_email", lambda **k: "")
    assert triage._tenant_mail_domain() == ""
    monkeypatch.setattr(org_people, "primary_email", lambda **k: "alex@example.com")
    assert triage._tenant_mail_domain() == "example.com"
    monkeypatch.setenv("TRIAGE_TENANT_DOMAIN", "corp.example")
    assert triage._tenant_mail_domain() == "corp.example"
