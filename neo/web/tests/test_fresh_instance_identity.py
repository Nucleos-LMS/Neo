"""A fresh, non-default-org Neo instance must not think its primary user is the original deployment's owner.

Origin: standing up a separate Neo for a new org
(tools/instance_bootstrap.sh). The prompt composer had three single-deployment
assumptions that each misaddressed that org's admin on every web turn:

1. the web composer passes owner_email's LOCAL PART, and a bare name was
   rewritten to <name>@example.com, so harp@gmail.com became a stranger with
   no role, name or timezone;
2. the primary user was hardcoded by first name on the clock header;
3. PRE_PROVISIONED_IDENTITIES ("<owner> has pre-OAuth-ed ...") composed for the
   primary even on a box whose credentials directory is empty.

Since the de-hardcode (same task), the original deployment gets its identity
from the seed bundle like any other org; nothing here is special-cased.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import shared_prompts as sp  # noqa: E402


@pytest.fixture
def instance(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE users (email TEXT, name TEXT, role TEXT, is_primary INT)")
    c.execute("CREATE TABLE user_settings (user_email TEXT, settings_json TEXT)")
    c.execute("INSERT INTO users VALUES ('harper.e@gmail.com','Harper Example','super_admin',1)")
    c.execute("INSERT INTO users VALUES ('drew@other.example','Drew Q','member',0)")
    c.execute("INSERT INTO user_settings VALUES ('harper.e@gmail.com','{\"timezone\":\"America/New_York\"}')")
    c.commit()
    c.close()
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "empty-creds"))
    # Identity is resolved per call through org_config (env > org_kv > ...),
    # so the instance's primary is set the way a real box sets it.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "harper.e@gmail.com")
    return tmp_path


def test_short_name_resolves_to_the_real_users_row(instance):
    prof = sp._requester_profile("harper.e")
    assert prof["email"] == "harper.e@gmail.com"
    assert prof["role"] == "super_admin" and prof["is_primary"] is True
    assert prof["timezone"] == "America/New_York"
    # A member on a third domain resolves too, not to <name>@<org domain>.
    assert sp._requester_profile("drew")["email"] == "drew@other.example"


def test_unknown_short_name_falls_back_to_org_domain(instance):
    assert sp._requester_profile("nobody")["email"] == "nobody@gmail.com"


def test_like_wildcards_in_short_name_do_not_match(instance):
    # "_" is a LIKE wildcard; "d_ew" must not resolve to drew@other.example.
    assert sp._requester_profile("d_ew")["email"] == "d_ew@gmail.com"


def test_primary_of_a_new_instance_is_not_called_the_old_owner(instance):
    clock = sp.current_time_block(user="harper.e")
    assert "Avery" not in clock
    assert "Harper" in clock and "America/New_York" in clock
    ident = sp.requester_identity_block("harper.e")
    assert "Harper Example <harper.e@gmail.com>" in ident
    assert "Avery" not in ident
    assert "Harper Example is the SUPER ADMIN and primary user" in ident


def test_no_credentials_means_no_preprovisioned_identities(instance):
    block = sp.identities_block("harper.e")
    assert block == sp.NO_PROVISIONED_IDENTITIES
    assert "Avery" not in block and "oauth_tokens" not in block


_ROWS = [{"email": "harper.e@gmail.com", "token_file": "oauth_tokens.json",
          "primary": True}]


def test_identity_rows_compose_for_the_primary_only(instance, monkeypatch):
    """Identities come from the org's provisioned_identity rows (the seed),
    not from a hardcoded block: the primary is taught them, a member is told
    they are off limits."""
    monkeypatch.setattr(sp, "_provisioned_rows", lambda: list(_ROWS))
    pre = sp.identities_block("harper.e")
    assert pre == sp.render_pre_provisioned(_ROWS)
    assert "harper.e@gmail.com" in pre and "Avery" not in pre
    assert sp.identities_block("drew") == sp.NON_PRIMARY_IDENTITIES


def test_unconfigured_primary_clock_names_nobody(monkeypatch, tmp_path):
    """No legacy wording any more: an instance with no primary configured
    says "the user", never another deployment's owner."""
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.delenv("NEO_PRIMARY_USER", raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "missing.db"))
    assert not sp._legacy_primary()
    assert "Avery" not in sp.current_time_block(user=None)


def test_identities_compose_without_visible_token_files(instance, monkeypatch):
    """The primary keeps its identity teaching even where this process cannot
    see the token files (CI runner, isolated turn user): the rows are the
    source, the files are not checked. Gating on the file alone once dropped
    the teaching from every prod-shaped prompt in CI."""
    monkeypatch.setattr(sp, "_provisioned_rows", lambda: list(_ROWS))
    monkeypatch.setenv("NEO_CREDS_DIR", str(instance / "empty"))
    assert sp.identities_block(None) == sp.render_pre_provisioned(_ROWS)
