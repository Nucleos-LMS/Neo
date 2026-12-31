"""De-hardcode (swarm 2, H3): org values in neo/web/ and tools/ come from org
settings, and an unconfigured install degrades to NEUTRAL behaviour — never
another organization's names, mailboxes or channels."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web import org_settings  # noqa: E402


@pytest.fixture
def unconfigured(monkeypatch):
    """No org setting has a value; env carries no assistant name."""
    for var in ("NEO_ASSISTANT_NAME", "ECHO_ASSISTANT_NAME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(org_settings.org_config, "get", lambda key, db=None: None)
    monkeypatch.setattr(org_settings, "primary_user_email", lambda db=None: "")
    monkeypatch.setattr(org_settings, "assistant_mailbox", lambda db=None: "")
    monkeypatch.setattr(org_settings, "internal_domains", lambda db=None: set())
    return org_settings


def _configure(monkeypatch, values: dict):
    monkeypatch.setattr(org_settings.org_config, "get",
                        lambda key, db=None: values.get(key))


# --- org_settings defaults -------------------------------------------------

def test_unconfigured_defaults_are_neutral(unconfigured):
    assert unconfigured.assistant_name() == "Neo"
    assert unconfigured.csv("clickup_known_assignees") == []
    assert unconfigured.google_secondary_identities() == {}
    assert unconfigured.is_secondary_google_slug("google_altpersonal") is False
    assert unconfigured.display_name_for("") == "the requester"
    summary = unconfigured.org_summary()
    assert summary == {"assistant_name": "Neo", "product_name": "Neo",
                       "assistant_mailbox": "", "internal_domains": []}


def test_assistant_name_env_accepts_both_prefixes(unconfigured, monkeypatch):
    monkeypatch.setenv("ECHO_ASSISTANT_NAME", "Legacy")
    assert unconfigured.assistant_name() == "Legacy"
    monkeypatch.setenv("NEO_ASSISTANT_NAME", "Nova")
    assert unconfigured.assistant_name() == "Nova"


def test_configured_assistant_name_and_identities(unconfigured, monkeypatch):
    _configure(monkeypatch, {
        "assistant_name": "Iris",
        "google_secondary_identities": json.dumps([
            {"slug": "google_altpersonal", "expected_account": "alex@example.com",
             "display_name": "Google (Alex personal)"}]),
    })
    assert org_settings.assistant_name() == "Iris"
    ids = org_settings.google_secondary_identities()
    assert ids["google_altpersonal"]["expected_account"] == "alex@example.com"
    assert org_settings.is_secondary_google_slug("google_altpersonal")


def test_bad_secondary_identity_json_means_none(unconfigured, monkeypatch):
    _configure(monkeypatch, {"google_secondary_identities": "{not json"})
    assert org_settings.google_secondary_identities() == {}


def test_display_name_falls_back_to_local_part(unconfigured):
    assert org_settings.display_name_for("alex.example@example.com") == "Alex"


# --- app catalog slug map ----------------------------------------------------

def test_slug_map_folds_by_shape_not_by_name(unconfigured, monkeypatch):
    from neo.web import app_catalog
    m = app_catalog.SLUG_TO_APP
    assert m.get("google_primary") == "google"
    # per-person browser rows fold under their app by shape
    assert m.get("airbnb_alex_browser") == "airbnb"
    assert "airbnb_alex_browser" in m
    assert m.get("airbnb_browser") == "airbnb"         # the static row
    assert m.get("unknown_browser") is None
    # a secondary Google slug maps only once the org configures it
    assert m.get("google_altpersonal") is None
    _configure(monkeypatch, {"google_secondary_identities": json.dumps(
        [{"slug": "google_altpersonal", "expected_account": "alex@example.com"}])})
    assert m.get("google_altpersonal") == "google"


def test_slug_map_names_no_person_slugs():
    # every static key is a product/method slug, never <app>_<person>_<method>
    from neo.web.app_catalog import _STATIC_SLUG_TO_APP
    for slug in _STATIC_SLUG_TO_APP:
        parts = slug.split("_")
        assert not (len(parts) >= 3 and parts[-1] == "browser"
                    and parts[0] in ("airbnb", "facebook", "salesforce")), slug


# --- legal pages ---------------------------------------------------------------

def test_legal_page_unconfigured_is_generic(unconfigured):
    from neo.web.routes import legal
    html = legal._render("Privacy", legal._PRIVACY_BODY)
    assert "Neo" in html
    assert "the operator" in html
    assert "Questions? Contact" not in html      # no contact configured -> no line


def test_legal_page_uses_configured_contact(unconfigured, monkeypatch):
    from neo.web.routes import legal
    _configure(monkeypatch, {"org_name": "Example Co",
                             "legal_contact_email": "legal@example.com"})
    html = legal._render("Terms", legal._TERMS_BODY)
    assert "Example Co" in html
    assert "legal@example.com" in html


# --- reconcile mirror prefix --------------------------------------------------

def test_mirror_prefix_matches_any_workspace_link():
    from neo.web import reconcile
    pat = reconcile._MIRROR_PREFIX
    assert pat.search("(via web): hello")
    assert pat.search("(via iMessage): hi")
    assert pat.search("(via <https://neo.example.com/app/tasks/3|web>): hi")
    assert not pat.search("plain text with no mirror prefix")


# --- fast lane prompt ------------------------------------------------------------

def test_fast_lane_system_prompt_uses_assistant_name(unconfigured, monkeypatch):
    from neo.web import fast_lane
    assert "<<A>>" in fast_lane._SYSTEM
    out = fast_lane._system()
    assert "<<A>>" not in out and "Neo" in out
    _configure(monkeypatch, {"assistant_name": "Iris"})
    assert "Iris" in fast_lane._system()


# --- contacts tenant label ----------------------------------------------------------

def test_tenant_company_label(unconfigured, monkeypatch):
    from neo.web.routes import contacts
    assert contacts._tenant_company() == "Tenant member"
    _configure(monkeypatch, {"org_name": "Example Co"})
    assert contacts._tenant_company() == "Example Co (tenant member)"


# --- anti-pattern monitor DM guard ------------------------------------------------

def test_anti_pattern_monitor_dm_guard_is_env_driven(monkeypatch):
    monkeypatch.delenv("NEO_DM_CHANNEL", raising=False)
    apm = importlib.import_module("anti_pattern_monitor")
    apm = importlib.reload(apm)
    assert apm.PRIMARY_DM == ""
    monkeypatch.setenv("NEO_DM_CHANNEL", "D0XXXXXXXX")
    apm = importlib.reload(apm)
    assert apm.PRIMARY_DM == "D0XXXXXXXX"
    monkeypatch.delenv("NEO_DM_CHANNEL", raising=False)
    importlib.reload(apm)


# --- promotion engine merge identity ------------------------------------------------

def test_promote_engine_identity_neutral_by_default():
    src = (ROOT / "tools" / "neo_promote.py").read_text()
    assert "user.email=echo@" not in src
    assert '"promotion-engine@localhost"' in src
    # NEO_ first, legacy ECHO_ via the stdlib _env_get copy (lane neoenv)
    assert '_env_get("NEO_PROMOTE_EMAIL")' in src


def _promote_with_db(monkeypatch, tmp_path, rows):
    import importlib.util, json, sqlite3
    db = tmp_path / "state.db"
    if rows is not None:
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE org_kv (key TEXT PRIMARY KEY, value TEXT)")
        for k, v in rows.items():
            c.execute("INSERT INTO org_kv VALUES (?, ?)", (k, json.dumps(v)))
        c.commit(); c.close()
    for v in ("NEO_PROMOTE_EMAIL", "ECHO_PROMOTE_EMAIL", "NEO_PROMOTE_NAME", "ECHO_PROMOTE_NAME"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    spec = importlib.util.spec_from_file_location("_ep_identity", ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, db


def test_promote_engine_identity_from_org_settings(monkeypatch, tmp_path):
    mod, _ = _promote_with_db(monkeypatch, tmp_path, {
        "assistant_name": "Atlas", "assistant_mailbox": "atlas@example.com"})
    assert mod._engine_identity() == ("Atlas (promotion engine)", "atlas@example.com")


def test_promote_engine_identity_env_beats_org(monkeypatch, tmp_path):
    mod, _ = _promote_with_db(monkeypatch, tmp_path, {
        "assistant_name": "Atlas", "assistant_mailbox": "atlas@example.com"})
    monkeypatch.setattr(mod, "_ENGINE_EMAIL", "ops@example.org")
    monkeypatch.setattr(mod, "_ENGINE_NAME", "Ops Bot")
    assert mod._engine_identity() == ("Ops Bot", "ops@example.org")


def test_promote_engine_identity_neutral_when_unseeded(monkeypatch, tmp_path):
    mod, db = _promote_with_db(monkeypatch, tmp_path, None)
    assert mod._engine_identity() == ("Neo (promotion engine)", "promotion-engine@localhost")
    assert not db.exists()          # a read never mints a state.db


def test_promote_engine_identity_rejects_malformed_mailbox(monkeypatch, tmp_path):
    mod, _ = _promote_with_db(monkeypatch, tmp_path, {"assistant_mailbox": "x\ny@example.com"})
    assert mod._engine_identity()[1] == "promotion-engine@localhost"
