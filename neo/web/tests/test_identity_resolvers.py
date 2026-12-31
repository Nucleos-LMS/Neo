"""De-hardcoded deployment identity — Neo onboarding, workstream D step 6.

The original deployment's owner, mailbox, domains and hostname used to be
literal fallbacks scattered through platform code. They now resolve through
org_config: env > org_kv > the legacy value ONLY on a migrated/unknown
install > nothing. A FRESH install must never inherit another org's identity;
a migrated install (prod) must keep exactly what it had.
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "neo" / "core"))

from neo.core import org_config as oc  # noqa: E402

ENV = ("ECHO_PRIMARY_USER", "ECHO_EMAIL_ADDRESSES", "VULCAN_ALLOWED_DOMAINS",
       "VULCAN_PUBLIC_URL", "ECHO_PUBLIC_ORIGIN")


def _install(tmp_path, monkeypatch, *, migrated: bool, settings=None):
    for v in ENV:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    db = tmp_path / "state.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE users (email TEXT, name TEXT, role TEXT)")
    if migrated:
        c.execute("INSERT INTO users VALUES ('a@x.example','a','super_admin')")
    c.commit()
    c.close()
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(oc, "_configured_db", None, raising=False)
    oc._clear_cache()
    oc.ensure_table(db)
    for k, v in (settings or {}).items():
        oc.set(k, v, db=db)
    oc._clear_cache()
    return db


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    return _install(tmp_path, monkeypatch, migrated=False)


@pytest.fixture()
def acme(tmp_path, monkeypatch):
    return _install(tmp_path, monkeypatch, migrated=False, settings={
        "primary_user_email": "boss@example.net",
        "assistant_mailbox": "neo@example.net",
        "allowed_email_domains": "example.net",
        "public_base_url": "https://neo.example.net/",
    })


@pytest.fixture()
def migrated(tmp_path, monkeypatch):
    return _install(tmp_path, monkeypatch, migrated=True)


# ------------------------------------------------------------- resolvers

def test_fresh_install_has_no_borrowed_identity(fresh):
    assert oc.primary_user_email() == ""
    assert oc.assistant_mailbox() == ""
    assert oc.internal_email_domains() == set()
    assert oc.public_url("/app/tasks/3") == "/app/tasks/3"   # relative, never another host


def test_configured_install_uses_its_own(acme):
    assert oc.primary_user_email() == "boss@example.net"
    assert oc.internal_email_domains() == {"example.net"}
    assert oc.public_url("app") == "https://neo.example.net/app"


def test_migrated_install_borrows_nothing_from_code(migrated):
    # The legacy constants are gone: an unseeded migrated install is neutral.
    assert oc.primary_user_email() == ""
    assert oc.assistant_mailbox() == ""
    assert oc.internal_email_domains() == set()
    assert oc.public_base_url() == ""


def test_seeded_migrated_install_keeps_its_values(migrated):
    for k, v in {"primary_user_email": "boss@example.com",
                 "assistant_mailbox": "neo@example.com",
                 "allowed_email_domains": "example.com",
                 "public_base_url": "https://neo.example.com"}.items():
        oc.set(k, v, db=migrated)
    oc._clear_cache()
    assert oc.primary_user_email() == "boss@example.com"
    assert oc.assistant_mailbox() == "neo@example.com"
    assert "example.com" in oc.internal_email_domains()
    assert oc.public_url("/app") == "https://neo.example.com/app"


def test_env_still_wins(acme, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "Env@Example.net")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://env.example.net")
    assert oc.primary_user_email() == "env@example.net"
    assert oc.public_url("/x") == "https://env.example.net/x"


# --------------------------------------------------------- prompt identity

def test_prompt_cc_rule_names_this_orgs_mailbox(acme):
    from neo.core import shared_prompts as sp
    assert "neo@example.net" in sp._cc_rule(True)
    assert "nucleos" not in sp._cc_rule(True) + sp._cc_rule(False)


def test_prompt_cc_rule_on_a_fresh_install_names_no_address(fresh):
    from neo.core import shared_prompts as sp
    txt = sp._cc_rule(True) + sp._cc_rule(False)
    assert "@org7.example" not in txt and "assistant's own mailbox" in txt


def test_prompt_identity_is_resolved_per_call_not_at_import(fresh, tmp_path):
    from neo.core import shared_prompts as sp
    assert sp._primary_email() == "" and not sp._legacy_primary()
    oc.set("primary_user_email", "boss@example.net", db=fresh)   # the wizard, later
    oc._clear_cache()
    assert sp._primary_email() == "boss@example.net"
    assert sp._org_domain() == "example.net"
    assert sp._is_primary_email("boss@example.net")


def test_fresh_primary_matches_nobody(fresh):
    from neo.core import shared_prompts as sp
    assert not sp._is_primary_email("") and not sp._is_primary_email(None)


def test_migrated_prompt_names_no_baked_in_org(migrated):
    from neo.core import shared_prompts as sp
    assert not sp._legacy_primary()
    assert "nucleos" not in sp._cc_rule(True) + sp._cc_rule(False)


# ------------------------------------------------------------ route helpers

def test_broker_cc_follows_the_org(acme):
    from neo.web.routes import broker
    assert broker._echo_cc() == "neo@example.net"


def test_broker_cc_is_empty_on_a_fresh_install(fresh):
    from neo.web.routes import broker
    assert broker._echo_cc() == ""


def test_app_ui_origin_follows_the_org(acme):
    from neo.web.routes import app_ui
    assert app_ui.main_origin() == "https://neo.example.net"


def test_org_invite_link_uses_the_request_origin_when_unset(fresh):
    from types import SimpleNamespace
    from neo.web.routes import org
    req = SimpleNamespace(base_url="https://box.example:8443/",
                          app=SimpleNamespace(state=SimpleNamespace(store=None)))
    assert org._echo_app_url(req) == "https://box.example:8443/app"


# ------------------------------------------------- no literal sites remain

# Any hardcoded URL or mailbox used as an `or "..."` fallback, and any literal
# comma-separated pair of domains (an allow-list belongs in org_config).
LITERAL = re.compile(
    r'or\s+"(?:https://[a-z0-9.-]+\.[a-z]{2,}|[a-z0-9._-]+@[a-z0-9.-]+\.[a-z]{2,})"'
    r'|"[a-z0-9-]+\.(?:com|org|net),[a-z0-9-]+\.(?:com|org|net)"')
SCOPE = ["neo/web/routes/broker.py", "neo/web/routes/org.py", "neo/web/routes/app_ui.py",
         "neo/web/routes/tasks.py", "neo/web/routes/api.py", "neo/domain/draft_send.py",
         "neo/domain/app_service.py",
         "neo/channels/email_channel.py", "neo/core/self_improve.py"]


@pytest.mark.parametrize("rel", SCOPE)
def test_no_literal_identity_fallback(rel):
    src = (ROOT / rel).read_text()
    # The ImportError fallback in broker._echo_cc is the one sanctioned copy
    # (it mirrors the pre-Neo env read when org_config cannot be imported).
    src = re.sub(r"def _echo_cc\(\).*?\n\n\n", "", src, flags=re.S)
    hits = [m.group(0) for m in LITERAL.finditer(src)]
    assert hits == [], f"{rel}: {hits}"
