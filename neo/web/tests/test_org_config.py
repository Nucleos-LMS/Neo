"""neo/core/org_config.py + /api/org/config (Neo distribution, workstream D).

Pins: typed validation, the one-time install classification (an existing
install keeps its behaviour, a fresh one gets the defaults), reads that never
create a DB, legacy fallbacks only off a fresh install, and the API's gates.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import org_config as oc  # noqa: E402


def _db_with_users(path: Path, users=(("a@x.example", "super_admin"),)):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE users (email TEXT, name TEXT, role TEXT)")
    for e, r in users:
        c.execute("INSERT INTO users VALUES (?,?,?)", (e, e, r))
    c.commit()
    c.close()


def test_fresh_install_defaults(tmp_path, monkeypatch):
    db = tmp_path / "fresh.db"
    sqlite3.connect(db).close()
    oc.ensure_table(db)
    assert oc.install_kind(db=db) == "fresh"
    assert oc.get("allow_neo_mods", db=db) is False
    assert oc.get("share_usage_stats", db=db) is False
    assert oc.get("publisher_enabled", db=db) is False
    assert oc.get("auth_password_enabled", db=db) is True
    assert oc.get("ai_billing_policy", db=db) == "seat_then_api_key"
    assert oc.get("update_channel", db=db) == "stable"
    assert oc.neo_mods_allowed(db=db) is False
    # No prod-org identity leaks onto a fresh install.
    for var in ("ECHO_PRIMARY_USER", "ECHO_EMAIL_ADDRESSES",
                "VULCAN_ALLOWED_DOMAINS", "VULCAN_PUBLIC_URL"):
        monkeypatch.delenv(var, raising=False)
    assert oc.primary_user_email(db=db) == ""
    assert oc.assistant_mailbox(db=db) == ""
    assert oc.allowed_email_domains(db=db) == set()
    assert oc.public_base_url(db=db) == ""
    assert oc.legacy_fallback(db=db) is False


def test_existing_install_migrates_current_behaviour(tmp_path, monkeypatch):
    for var in ("ECHO_PRIMARY_USER", "ECHO_EMAIL_ADDRESSES",
                "VULCAN_ALLOWED_DOMAINS", "VULCAN_PUBLIC_URL"):
        monkeypatch.delenv(var, raising=False)
    db = tmp_path / "prod.db"
    _db_with_users(db)
    oc.ensure_table(db)
    assert oc.install_kind(db=db) == "migrated"
    assert oc.get("allow_neo_mods", db=db) is True
    assert oc.get("auth_password_enabled", db=db) is False
    assert oc.get("auth_google_enabled", db=db) is None  # follows config
    # No org identity is baked into code any more: an unseeded migrated
    # install is neutral; its values arrive via the seed bundle or env.
    assert oc.legacy_fallback(db=db) is True
    assert not oc.get("primary_user_email", db=db)
    assert oc.assistant_mailbox(db=db) == ""
    assert oc.allowed_email_domains(db=db) == set()
    assert oc.public_base_url(db=db) == ""
    # The migration runs ONCE: an admin's later change sticks.
    oc.set("allow_neo_mods", False, by="a@x.example", db=db)
    oc.ensure_table(db)
    assert oc.get("allow_neo_mods", db=db) is False


def test_migration_records_env_not_constants(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "Boss@Example.net")
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", "neo@example.net,other@example.net")
    db = tmp_path / "acme.db"
    _db_with_users(db)
    oc.ensure_table(db)
    monkeypatch.delenv("ECHO_PRIMARY_USER")
    monkeypatch.delenv("ECHO_EMAIL_ADDRESSES")
    assert oc.primary_user_email(db=db) == "boss@example.net"
    assert oc.assistant_mailbox(db=db) == "neo@example.net"


def test_reads_never_create_a_database(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(missing))
    assert oc.get("allow_neo_mods") is False
    assert oc.all()["update_mode"] == "manual"
    assert oc.install_kind() is None
    assert oc.legacy_fallback() is True       # unknown -> legacy behaviour
    assert oc.neo_mods_allowed() is True      # unknown -> legacy behaviour
    assert not missing.exists()


def test_implicit_default_db_is_not_migrated_by_a_read(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _db_with_users(db)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    oc.get("allow_neo_mods")
    c = sqlite3.connect(db)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
    c.close()
    assert "org_kv" not in tables


def test_store_like_objects_resolve_db_path(tmp_path):
    class _S:  # Store / ScopedStore shape
        def __init__(self, p):
            self.db_path = p

    class _Scoped:
        def __init__(self, base):
            self._base = base

    db = tmp_path / "s.db"
    sqlite3.connect(db).close()
    oc.set("org_name", "Acme", by="x@y.z", db=_Scoped(_S(db)))
    assert oc.get("org_name", db=db) == "Acme"


@pytest.mark.parametrize("key,value", [
    ("allow_neo_mods", "maybe"),
    ("ai_billing_policy", "free_lunch"),
    ("update_channel", "nightly"),
    ("update_window", "2am-5am"),
    ("primary_user_email", "not-an-email"),
    ("public_base_url", "ftp://x"),
    ("org_name", 7),
    ("auth_password_enabled", None),
])
def test_bad_values_refused(tmp_path, key, value):
    with pytest.raises(oc.OrgConfigError):
        oc.set(key, value, db=tmp_path / "v.db")


def test_unknown_key_refused(tmp_path):
    with pytest.raises(oc.OrgConfigError):
        oc.set("_install_kind", "fresh", db=tmp_path / "v.db")
    with pytest.raises(oc.OrgConfigError):
        oc.get("no_such_key")


def test_coercion(tmp_path):
    db = tmp_path / "c.db"
    assert oc.set("share_usage_stats", "on", db=db) is True
    assert oc.set("update_channel", " BETA ", db=db) == "beta"
    assert oc.set("allowed_email_domains", "@Example.net, b.io ,", db=db) == "example.net,b.io"
    assert oc.set("public_base_url", "https://neo.example.net/", db=db) == "https://neo.example.net"
    assert oc.set("auth_google_enabled", None, db=db) is None


def test_string_cap_default_and_per_key_override():
    # Prose settings keep the 2000-char cap.
    with pytest.raises(oc.OrgConfigError):
        oc.coerce("org_name", "x" * (oc.STR_MAX + 1))
    # A JSON-table key that declares MAX_LEN takes a multi-KB value (the
    # redirect map seeded on the original deployment was ~6 KB).
    big = "{" + ",".join(f'"/static/d{i}/": "app_{i}"' for i in range(400)) + "}"
    assert len(big) > oc.STR_MAX
    assert oc.coerce("legacy_static_redirects", big) == big
    # ...but not past its own cap.
    with pytest.raises(oc.OrgConfigError):
        oc.coerce("legacy_static_redirects", "x" * (oc._MAX_LEN["legacy_static_redirects"] + 1))


def test_max_len_only_for_own_keys_and_ceiling(monkeypatch):
    import types
    from neo.core import org_keys
    fake = types.ModuleType("neo.core.org_keys.zz_fake")
    fake.KEYS = {"zz_fake_key": (str, "", "d", True)}
    fake.MAX_LEN = {"zz_fake_key": 10 ** 9, "org_name": 50000}
    monkeypatch.setitem(sys.modules, "neo.core.org_keys.zz_fake", fake)
    monkeypatch.setattr(org_keys, "iter_modules", lambda: ["zz_fake"])
    got = org_keys.load_max_len()
    assert "org_name" not in got                  # can't widen another module's key
    assert got["zz_fake_key"] == 10 ** 9
    monkeypatch.setattr(oc, "_MAX_LEN", {})
    monkeypatch.setattr(oc, "REGISTRY", dict(oc.REGISTRY))
    oc._merge_org_keys()
    assert oc._MAX_LEN["zz_fake_key"] == oc.STR_MAX_CEILING


def test_set_many_is_all_or_nothing(tmp_path):
    db = tmp_path / "m.db"
    with pytest.raises(oc.OrgConfigError):
        oc.set_many({"org_name": "Acme", "update_mode": "sometimes"}, db=db)
    assert oc.get("org_name", db=db) == ""


def test_env_wins_over_org_kv(tmp_path, monkeypatch):
    db = tmp_path / "e.db"
    oc.set("primary_user_email", "kv@example.net", db=db)
    monkeypatch.setenv("ECHO_PRIMARY_USER", "env@example.net")
    assert oc.primary_user_email(db=db) == "env@example.net"
    monkeypatch.delenv("ECHO_PRIMARY_USER")
    assert oc.primary_user_email(db=db) == "kv@example.net"


# ---------------------------------------------------------------- API ----
SUPER = "boss@example.net"
MEMBER = "pat@example.net"


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{SUPER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_CLIENT_ID", raising=False)
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    app.state.store.upsert_user(email, name=email.split("@")[0])
    app.state.store.set_user_role(email, role)


def test_api_gates(client, app):
    assert client.get("/api/org/config").status_code == 401
    assert client.patch("/api/org/config", json={"org_name": "x"}).status_code == 401
    _login(client, app, MEMBER, "member")
    assert client.get("/api/org/config").status_code == 403
    assert client.patch("/api/org/config", json={"org_name": "x"}).status_code == 403


def test_api_get_patch_roundtrip(client, app):
    _login(client, app, SUPER, "super_admin")
    r = client.get("/api/org/config")
    assert r.status_code == 200
    body = r.json()
    assert body["install_kind"] == "fresh"   # app booted before any user
    assert body["values"]["allow_neo_mods"] is False
    assert {row["key"] for row in body["registry"]} == set(oc.REGISTRY)
    r = client.patch("/api/org/config", json={"org_name": "Acme",
                                              "update_channel": "beta"})
    assert r.status_code == 200, r.text
    assert r.json()["values"]["org_name"] == "Acme"
    assert client.get("/api/org/config").json()["values"]["update_channel"] == "beta"


def test_api_patch_validation(client, app):
    _login(client, app, SUPER, "super_admin")
    assert client.patch("/api/org/config", json={"nope": 1}).status_code == 400
    r = client.patch("/api/org/config", json={"org_name": "A", "update_mode": "x"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_value"
    assert client.get("/api/org/config").json()["values"]["org_name"] == ""
    assert client.patch("/api/org/config", json=[1]).status_code == 400


def test_public_config_hides_admin_only(client, app):
    r = client.get("/api/org/config/public")
    assert r.status_code == 200
    body = r.json()
    for k, (_t, _d, _desc, admin_only) in oc.REGISTRY.items():
        assert (k in body) is (not admin_only), k
    # Fresh install, no OAuth clients: password only.
    assert body["sign_in_methods"] == {"password": True, "google": False,
                                       "microsoft": False}


# --- the org AI API key after setup (install-gaps) --------------

GOOD_KEY = "sk-ant-api03-invented-example-value"


@pytest.fixture
def key_box(client, app, monkeypatch, tmp_path):
    from neo.core import secret_write, spawn_options as so
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setattr(secret_write, "_creds_dir", lambda: creds)
    monkeypatch.delenv(so.KEY_ENV, raising=False)
    monkeypatch.setattr(so, "service_env_value", lambda *a, **k: "")
    _login(client, app, SUPER, "super_admin")
    return creds


def test_ai_key_add_and_replace_never_shown_back(client, key_box):
    from neo.core import spawn_options as so
    assert client.get("/api/org/config/ai-key").json() == {"configured": False, "source": ""}
    for key in (GOOD_KEY, GOOD_KEY + "-2"):
        r = client.put("/api/org/config/ai-key", json={"api_key": f" {key}\n"})
        assert r.status_code == 200, r.text
        assert "sk-ant" not in r.text
        assert so.org_card_api_key() == key  # the same card first-run setup writes
    r = client.get("/api/org/config/ai-key")
    assert r.json() == {"configured": True, "source": "card"} and "sk-ant" not in r.text


@pytest.mark.parametrize("bad", ["", "hello", "sk-ant-oat01-a-seat-token", "sk-ant-a b", None, 5])
def test_ai_key_bad_values_are_refused_and_not_echoed(client, key_box, bad):
    r = client.put("/api/org/config/ai-key", json={"api_key": bad})
    assert r.status_code == 400 and not list(key_box.iterdir())
    if isinstance(bad, str) and bad:
        assert bad not in r.text


def test_ai_key_from_the_server_env_is_not_shadowed(client, key_box, monkeypatch):
    from neo.core import spawn_options as so
    monkeypatch.setenv(so.KEY_ENV, GOOD_KEY)
    assert client.get("/api/org/config/ai-key").json()["source"] == "server"
    r = client.put("/api/org/config/ai-key", json={"api_key": GOOD_KEY + "-2"})
    assert r.status_code == 409 and "sk-ant" not in r.text
    assert not list(key_box.iterdir())


def test_ai_key_write_failure_logs_no_key(client, key_box, monkeypatch, caplog):
    from neo.core import spawn_options as so

    def boom(key):
        raise RuntimeError(f"cannot write {key}")
    monkeypatch.setattr(so, "store_org_api_key", boom)
    r = client.put("/api/org/config/ai-key", json={"api_key": GOOD_KEY})
    assert r.status_code == 500 and GOOD_KEY not in r.text and GOOD_KEY not in caplog.text


def test_ai_key_is_for_super_admins_in_person(client, app, key_box, monkeypatch):
    from neo.web.routes import vault
    with monkeypatch.context() as m:
        m.setattr(vault, "_is_turn", lambda request: True)
        assert client.put("/api/org/config/ai-key", json={"api_key": GOOD_KEY}).status_code == 403
    for role in ("member", "admin"):
        app.state.store.set_user_role(SUPER, role)
        assert client.get("/api/org/config/ai-key").status_code == 403
        assert client.put("/api/org/config/ai-key", json={"api_key": GOOD_KEY}).status_code == 403
    client.cookies.clear()
    assert client.get("/api/org/config/ai-key").status_code == 401
    assert client.put("/api/org/config/ai-key", json={"api_key": GOOD_KEY}).status_code == 401
    assert not list(key_box.iterdir())


# --- per-person first-run tour, and one name per person ---------------------

def test_tour_state_is_kept_per_person(client, app):
    _login(client, app, SUPER, "super_admin")
    assert client.get("/api/settings").json()["settings"]["onboarding_tour"] == ""
    r = client.patch("/api/settings", json={"onboarding_tour": "skipped"})
    assert r.status_code == 200, r.text
    client.patch("/api/settings", json={"onboarding_tour": "nonsense"})
    assert client.get("/api/settings").json()["settings"]["onboarding_tour"] == "skipped"
    client.cookies.clear()
    _login(client, app, MEMBER, "member")
    assert client.get("/api/settings").json()["settings"]["onboarding_tour"] == ""


def test_participants_carry_the_name_on_file(client, app):
    _login(client, app, SUPER, "super_admin")
    store = app.state.store
    store.upsert_user(SUPER, name="Robin Vale")
    n = client.post("/api/tasks", json={}).json()["task_number"]
    store.share_task(n, "no.record@example.com", shared_by=SUPER)
    body = client.get(f"/api/tasks/{n}/participants").json()
    assert (body["owner"], body["owner_name"]) == (SUPER, "Robin Vale")
    assert [p["name"] for p in body["participants"]] == [""]


def test_seat_token_refusal_fits_every_place_it_is_shown():
    """Setup and Settings share the sentence, and Settings has no seat field."""
    from neo.core.spawn_options import org_api_key_problem

    said = org_api_key_problem("sk-ant-oat01-a-seat-token")
    assert "seat token, not an API key" in said
    assert "seat field" not in said
    assert "oat01-a-seat" not in said
