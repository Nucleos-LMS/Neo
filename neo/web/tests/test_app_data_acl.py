"""A record's ``data_acl`` narrows who may read / write a SHARED app-data key.

Why it exists: an app's background job may publish data meant only for its
MANAGERS into shared keys (a summary report, an opt-in only a super admin may
flip). Without a rule, 'shared' means every viewer of the app may read and
write the key. Pinned here, each guard mutation-tested:

* a managers-only key reads as MISSING (404, not 403) for a plain viewer;
* the owner, a co-owner and a super admin read it;
* a plain viewer cannot PUT or DELETE a managers-write key;
* the key listing hides keys the viewer may not read;
* the Home stat card does not leak a managers-only key;
* an exact key rule beats a prefix, a longer prefix beats a shorter one;
* 'user' scope is untouched, and keys no rule names keep today's behaviour;
* the record validator refuses malformed rules, and a rule can only narrow.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

OWNER = "blair@example.com"
COOWNER = "casey@example.com"
VIEWER = "drew@example.com"
SUPER = "root@example.com"

HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"
APP = "ou_watch"
APP_HOST = "ou-watch.apps.echo.test"

ACL = [
    {"prefix": "tenant_", "read": "managers", "write": "managers"},
    {"key": "installs", "read": "managers", "write": "managers"},
    {"key": "report_optin", "write": "managers"},          # everyone reads
    {"key": "tenant_public_note", "read": "viewers"},     # exact beats prefix
    {"prefix": "tenant_shared_", "read": "viewers"},      # longer prefix wins
]
SPEC = {"slug": APP, "display_name": "OU Watch", "kind": "app",
        "identity_mode": "org", "category": "IT", "data_acl": ACL,
        "visibility": "org"}


def _seed_user(org_apps, email: str, role: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (uuid.uuid4().hex, email, role, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "acl.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-data-acl")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)

    for email in (OWNER, COOWNER, VIEWER):
        _seed_user(org_apps, email, "member")
    _seed_user(org_apps, SUPER, "super_admin")
    spec = dict(SPEC)
    vis = spec.pop("visibility")
    org_apps.add_app(spec, created_by=OWNER)
    org_apps.set_visibility(APP, vis, actor=OWNER)
    org_apps.add_owner(APP, COOWNER, actor=OWNER)
    app_ui_mod.put_file(APP, "index.html", b"<!doctype html><p>hi", actor=OWNER)

    # What the app's own server-side job publishes (not routed through the ACL).
    for k in ("tenant_abc_findings", "installs", "report_optin",
              "tenant_public_note", "tenant_shared_banner", "scan"):
        app_ui_mod.data_put(APP, k, f'"{k}"', scope="shared", viewer="system")

    who = {"email": VIEWER}
    monkeypatch.setattr(ui_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    class Api:
        apps, ui, routes = org_apps, app_ui_mod, ui_routes

        @staticmethod
        def url(viewer, path):
            tok = ui_routes.mint_token(APP, viewer)
            return f"https://{APP_HOST}/t/{tok}/_echo/{path}"

        @staticmethod
        def get(viewer, key, scope="shared"):
            return client.get(Api.url(viewer, f"data/{key}?scope={scope}"))

        @staticmethod
        def put(viewer, key, body, scope="shared"):
            return client.put(Api.url(viewer, f"data/{key}?scope={scope}"), content=body)

        @staticmethod
        def delete(viewer, key, scope="shared"):
            return client.delete(Api.url(viewer, f"data/{key}?scope={scope}"))

        @staticmethod
        def keys(viewer, scope="shared"):
            return client.get(Api.url(viewer, f"data?scope={scope}")).json()["keys"]

        @staticmethod
        def as_user(email):
            who["email"] = email
            return client

    return Api


# --- reads -------------------------------------------------------------------


def test_a_plain_viewer_cannot_read_a_managers_key_and_it_looks_missing(api):
    for key in ("tenant_abc_findings", "installs"):
        r = api.get(VIEWER, key)
        assert r.status_code == 404, key
        # byte-identical to a key that was never written
        assert r.json() == {"error": "no_value", "key": key}
        missing = api.get(VIEWER, "never_written_" + key)
        assert missing.status_code == 404


def test_owner_coowner_and_super_admin_read_a_managers_key(api):
    for who in (OWNER, COOWNER, SUPER):
        r = api.get(who, "tenant_abc_findings")
        assert r.status_code == 200, who
        assert r.json()["value"] == '"tenant_abc_findings"'


def test_unnamed_keys_and_user_scope_are_unchanged(api):
    assert api.get(VIEWER, "scan").status_code == 200
    assert api.put(VIEWER, "tenant_abc_findings", "mine", scope="user").status_code == 200
    r = api.get(VIEWER, "tenant_abc_findings", scope="user")
    assert r.status_code == 200 and r.json()["value"] == "mine"


def test_exact_key_beats_prefix_and_longer_prefix_wins(api):
    assert api.get(VIEWER, "tenant_public_note").status_code == 200
    assert api.get(VIEWER, "tenant_shared_banner").status_code == 200
    # ...but the write half of the broader prefix rule still holds for both
    # (the narrower rules only set read, so write falls through to... nothing:
    # a matched rule without the op means default for that op).
    assert api.ui.data_acl_rule(SPEC, "tenant_public_note")["key"] == "tenant_public_note"
    assert api.ui.data_acl_rule(SPEC, "tenant_shared_x")["prefix"] == "tenant_shared_"
    assert api.ui.data_acl_rule(SPEC, "tenant_x")["prefix"] == "tenant_"
    assert api.ui.data_acl_rule(SPEC, "scan") is None


def test_read_viewers_write_managers(api):
    assert api.get(VIEWER, "report_optin").status_code == 200
    r = api.put(VIEWER, "report_optin", '{"t1":{"auto_send":true,"by":"x"}}')
    assert r.status_code == 403 and r.json()["error"] == "forbidden"
    assert api.ui.data_get(APP, "report_optin", scope="shared", viewer="x") == '"report_optin"'
    assert api.put(SUPER, "report_optin", '{"ok":1}').status_code == 200


# --- writes ------------------------------------------------------------------


def test_a_plain_viewer_cannot_write_or_delete_a_managers_key(api):
    assert api.put(VIEWER, "tenant_abc_findings", "forged").status_code == 403
    assert api.put(VIEWER, "tenant_new_scan", "planted").status_code == 403
    assert api.delete(VIEWER, "installs").status_code == 403
    v = api.ui.data_get(APP, "tenant_abc_findings", scope="shared", viewer="x")
    assert v == '"tenant_abc_findings"'
    assert api.ui.data_get(APP, "installs", scope="shared", viewer="x") == '"installs"'
    assert api.ui.data_get(APP, "tenant_new_scan", scope="shared", viewer="x") is None


def test_a_manager_can_write_a_managers_key(api):
    assert api.put(COOWNER, "tenant_abc_findings", "updated").status_code == 200
    assert api.get(OWNER, "tenant_abc_findings").json()["value"] == "updated"
    assert api.delete(OWNER, "tenant_abc_findings").status_code == 200


# --- listing + other readers -------------------------------------------------


def test_key_listing_hides_unreadable_keys(api):
    seen = set(api.keys(VIEWER))
    assert "tenant_abc_findings" not in seen and "installs" not in seen
    assert {"scan", "report_optin", "tenant_public_note", "tenant_shared_banner"} <= seen
    assert {"tenant_abc_findings", "installs"} <= set(api.keys(OWNER))


def test_home_stat_card_does_not_leak_a_managers_key(api, monkeypatch):
    api.apps.update_app(APP, {"dashboard": {"data_key": "tenant_abc_findings"}},
                        actor=OWNER)
    api.ui.data_put(APP, "tenant_abc_findings", '{"value": 7, "label": "High findings"}',
                    scope="shared", viewer="system")
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "card_feed", lambda slug, org="default": {"scope": "shared"})
    r = api.as_user(VIEWER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r.status_code == 200
    assert r.json()["empty"] is True and r.json()["value"] is None
    r2 = api.as_user(OWNER).get(f"https://{ECHO_HOST}/api/apps/{APP}/card")
    assert r2.json()["value"] in (7, "7")


# --- the pure decision + the record validator --------------------------------


def test_data_allowed_fails_closed_and_skips_manager_lookup_when_unneeded(api):
    calls = []

    def mgr():
        calls.append(1)
        return False
    # no rule -> allowed, and the DB-backed check never ran
    assert api.ui.data_allowed(SPEC, "scan", "read", scope="shared", is_manager=mgr)
    assert api.ui.data_allowed(SPEC, "tenant_x", "read", scope="user", is_manager=mgr)
    assert calls == []
    # an unknown level (a hand-edited record) is managers-only, not open
    weird = {"data_acl": [{"key": "k", "read": "everyone"}]}
    assert not api.ui.data_allowed(weird, "k", "read", scope="shared", is_manager=mgr)
    with pytest.raises(ValueError):
        api.ui.data_allowed(SPEC, "k", "delete", scope="shared", is_manager=mgr)


@pytest.mark.parametrize("bad", [
    {"prefix": "tenant_"},                                  # neither op
    {"key": "a", "prefix": "b", "read": "managers"},        # both selectors
    {"read": "managers"},                                   # no selector
    {"key": "a", "read": "everyone"},                       # can't widen
    {"key": "a", "read": "public"},
    {"key": "../x", "read": "managers"},                    # bad key shape
    {"key": "a", "read": "managers", "who": "me"},          # unknown field
    "tenant_",                                              # not an object
])
def test_validator_refuses_malformed_rules(api, bad):
    assert api.ui.validate_data_acl([bad])


def test_validator_accepts_the_real_rules_and_record_carries_them(api):
    assert api.ui.validate_data_acl(ACL) == []
    assert api.ui.validate_data_acl("tenant_")
    assert api.ui.validate_data_acl([{"key": "a", "read": "managers"}] * 2)
    assert api.ui.validate_data_acl(
        [{"key": f"k{i}", "read": "managers"} for i in range(40)])
    assert api.apps.get_spec(APP)["data_acl"] == ACL
    with pytest.raises(Exception):
        api.apps.update_app(APP, {"data_acl": [{"key": "a", "read": "everyone"}]},
                            actor=OWNER)


def test_longest_prefix_wins_whatever_the_rule_order(api):
    for acl in ([{"prefix": "t_shared_", "read": "viewers"},
                 {"prefix": "t_", "read": "managers"}],
                [{"prefix": "t_", "read": "managers"},
                 {"prefix": "t_shared_", "read": "viewers"}]):
        spec = {"data_acl": acl}
        assert api.ui.data_acl_rule(spec, "t_shared_x")["prefix"] == "t_shared_"
        assert api.ui.data_acl_rule(spec, "t_secret")["prefix"] == "t_"
