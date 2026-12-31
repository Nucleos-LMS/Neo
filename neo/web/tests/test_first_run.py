"""First-run wizard (/setup, /api/first-run/*) — Neo onboarding, workstream D.

Pins: reachable only while no admin exists AND only with the installer's
one-time token (sha256 file, B's convention); one validated submit writes
org settings + the admin + password + AI credentials; secrets never come
back; the token file is deleted and the wizard closes for good.

Every test here runs with ``NEO_SETUP_EMAIL_CODE=off`` — the air-gapped kill
switch — so this file IS the proof that "off" keeps the single-factor
behaviour byte for byte. The emailed second factor (the default) is pinned in
``test_first_run_email_code.py``.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import org_config as oc  # noqa: E402
from neo.core import passwords as pw  # noqa: E402

RAW = "one-time-setup-token-abc123"
ADMIN = "boss@example.net"
PASSWORD = "correct horse battery"
SEAT = "sk-ant-oat01-" + "s" * 40
KEY = "sk-ant-api03-" + "k" * 40


@pytest.fixture(autouse=True)
def _fresh_limiters():
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    yield
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()


@pytest.fixture
def env(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    creds = tmp_path / "creds"
    creds.mkdir()
    tok = data / "setup-token.sha256"
    tok.write_text(hashlib.sha256(RAW.encode()).hexdigest() + "\n")
    monkeypatch.setenv("NEO_STATE_DB", str(data / "state.db"))
    monkeypatch.setenv("NEO_SETUP_TOKEN_FILE", str(tok))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_SETUP_EMAIL_CODE", "off")
    for v in ("ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS", "VULCAN_ALLOWED_DOMAINS",
              "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    import neo.web.app as m
    app = m.create_app()
    return {"app": app, "tok": tok, "creds": creds,
            "client": TestClient(app, base_url="https://testserver")}


def _body(**over):
    b = {"token": RAW, "org_name": "Acme", "org_kind": "organization",
         "admin_email": ADMIN, "admin_name": "Boss", "admin_password": PASSWORD,
         "ai_billing_policy": "seat_only", "seat_token": SEAT,
         "access_mode": "domain", "public_base_url": "https://neo.example.net",
         "update_mode": "manual", "update_channel": "stable",
         "share_usage_stats": False, "allow_neo_mods": False}
    b.update(over)
    return {k: v for k, v in b.items() if v is not None}


def test_fresh_instance_is_open_and_login_points_at_setup(env):
    c = env["client"]
    st = c.get("/api/first-run/status").json()
    assert st == {"open": True, "token_valid": False}
    assert c.get("/api/org/config/public").json()["setup_open"] is True
    assert "setup" in c.get("/login").text.lower()


def test_status_with_token_returns_defaults_not_secrets(env):
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["token_valid"] is True
    assert st["defaults"]["share_usage_stats"] is False
    assert st["defaults"]["allow_neo_mods"] is False
    assert st["defaults"]["ai_billing_policy"] in oc.BILLING_POLICIES
    assert set(st["choices"]["ai_billing_policy"]) == set(oc.BILLING_POLICIES)
    assert st["sign_in_methods"]["password"] is True


def test_setup_link_redirects_to_spa(env):
    r = env["client"].get(f"/setup?token={RAW}", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == f"/app/setup?token={RAW}"


@pytest.mark.parametrize("token", ["", "wrong", RAW + "x"])
def test_bad_token_refused_and_nothing_written(env, token):
    r = env["client"].post("/api/first-run/complete", json=_body(token=token))
    assert r.status_code == 403 and r.json()["error"] == "bad_setup_token"
    store = env["app"].state.store
    assert store.list_users() == []
    assert oc.get("org_name", db=store) == ""


def test_missing_token_file_refuses_everything(env):
    env["tok"].unlink()
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 403
    assert env["client"].get("/api/first-run/status",
                             params={"token": RAW}).json()["token_valid"] is False


def test_token_guessing_is_rate_limited(env):
    c = env["client"]
    for _ in range(pw.ADDR_LIMITER.limit):
        c.post("/api/first-run/complete", json=_body(token="guess"))
    r = c.post("/api/first-run/complete", json=_body())   # even the right one
    assert r.status_code == 429


def test_validation_is_all_or_nothing(env):
    c = env["client"]
    r = c.post("/api/first-run/complete",
               json=_body(admin_password="short", update_channel="nightly",
                          admin_email="nope"))
    assert r.status_code == 400
    fields = r.json()["fields"]
    assert {"admin_password", "update_channel", "admin_email"} <= set(fields)
    store = env["app"].state.store
    assert store.list_users() == []
    assert oc.get("org_name", db=store) == ""
    assert env["tok"].exists()


@pytest.mark.parametrize("url", ["", None, "   ", "neo.example.net", "ftp://neo.example.net",
                                 "https://", "https://neo.example.net/?x=1",
                                 "https://user@neo.example.net"])
def test_public_base_url_is_required_and_must_be_an_origin(env, url):
    """Every outbound link is built on public_base_url, so /setup will not
    finish without one (a missing value used to leave links pointing at
    nothing). Refused whole: no admin, no settings, wizard still open."""
    r = env["client"].post("/api/first-run/complete", json=_body(public_base_url=url))
    assert r.status_code == 400, r.text
    assert "public_base_url" in r.json()["fields"]
    store = env["app"].state.store
    assert store.list_users() == []
    assert oc.get("public_base_url", db=store) == ""
    assert env["tok"].exists()


def test_status_prefills_public_base_url_from_the_request_host(env):
    c = TestClient(env["app"], base_url="https://neo.example.net")
    st = c.get("/api/first-run/status", params={"token": RAW}).json()
    assert st["defaults"]["public_base_url"] == "https://neo.example.net"
    # nothing was written by asking
    assert oc.get("public_base_url", db=env["app"].state.store) == ""
    # a value already configured wins over the host
    oc.set("public_base_url", "https://configured.example.org", by="t",
           db=env["app"].state.store)
    st = c.get("/api/first-run/status", params={"token": RAW}).json()
    assert st["defaults"]["public_base_url"] == "https://configured.example.org"


def test_password_signin_cannot_be_disabled_by_wizard(env):
    r = env["client"].post("/api/first-run/complete",
                           json=_body(auth_password_enabled=False))
    assert r.status_code == 400
    assert "auth_password_enabled" in r.json()["fields"]


def test_api_key_only_requires_a_key_and_seat_token_is_not_a_key(env):
    c = env["client"]
    r = c.post("/api/first-run/complete",
               json=_body(ai_billing_policy="api_key_only", seat_token=None))
    assert r.status_code == 400 and "api_key" in r.json()["fields"]
    r = c.post("/api/first-run/complete", json=_body(api_key=SEAT))
    assert r.status_code == 400 and "api_key" in r.json()["fields"]


def test_complete_creates_admin_and_closes_for_good(env):
    c, app = env["client"], env["app"]
    store = app.state.store
    r = c.post("/api/first-run/complete", json=_body(api_key=KEY))
    assert r.status_code == 200, r.text
    out = r.json()
    raw = json.dumps(out)
    # Secrets never come back.
    assert SEAT not in raw and KEY not in raw and PASSWORD not in raw
    assert out["seat_connected"] is True and out["api_key_stored"] is True

    # Admin + password + session.
    row = store.get_user(ADMIN)
    assert row and row["role"] == "super_admin"
    assert pw.verify(ADMIN, PASSWORD, db=store)
    me = c.get("/api/me")
    assert me.status_code == 200 and ADMIN in me.text

    # Org settings written (org_kv), contract defaults honoured.
    assert oc.get("org_name", db=store) == "Acme"
    assert oc.get("ai_billing_policy", db=store) == "seat_only"
    assert oc.get("setup_completed", db=store) is True
    assert oc.get("share_usage_stats", db=store) is False
    assert oc.get("allow_neo_mods", db=store) is False
    assert oc.primary_user_email(db=store) == ADMIN
    assert oc.allowed_email_domains(db=store) == {"example.net"}

    # Seat stored through the existing write-only path, seat-first on.
    assert store.get_seat_token(ADMIN) == SEAT
    assert store.get_user_settings(ADMIN).get("seat_first") is True
    # Org key stored via the SECRET_CARD creds-file writer.
    keyfile = env["creds"] / "anthropic_api_key.json"
    assert json.loads(keyfile.read_text())["api_key"] == KEY
    assert (keyfile.stat().st_mode & 0o007) == 0   # writer policy: never world-readable

    # One-shot: token deleted, wizard closed even with a fresh token file.
    assert not env["tok"].exists()
    env["tok"].write_text(hashlib.sha256(RAW.encode()).hexdigest())
    r = c.post("/api/first-run/complete", json=_body(admin_email="evil@example.net"))
    assert r.status_code == 403 and r.json()["error"] == "setup_closed"
    assert c.get("/api/first-run/status", params={"token": RAW}).json() == {
        "open": False, "token_valid": False}
    assert c.get("/setup", follow_redirects=False).headers["location"] == "/login"
    assert store.get_user("evil@example.net") is None


def test_personal_instance_on_public_mail_opens_no_domain(env):
    r = env["client"].post("/api/first-run/complete",
                           json=_body(org_kind="organization",
                                      admin_email="someone@gmail.com"))
    assert r.status_code == 200, r.text
    assert oc.allowed_email_domains(db=env["app"].state.store) == set()


def test_existing_admin_means_closed_even_without_flag(env):
    store = env["app"].state.store
    store.upsert_user("old@example.net", "Old", "google")
    store.set_user_role("old@example.net", "owner")
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 403 and r.json()["error"] == "setup_closed"


# --- installer answers prefill the wizard (setup-prefill.json) -------------

def _write_prefill(env, **vals):
    f = env["tok"].parent / "setup-prefill.json"
    f.write_text(json.dumps(vals))
    return f


def test_installer_answers_prefill_the_wizard_without_writing_anything(env):
    store = env["app"].state.store
    _write_prefill(env, org_name="Devon Prospecting", org_kind="personal",
                   access_mode="tailscale", public_base_url="https://box.example-tailnet.ts.net",
                   admin_email="devon@example.org", admin_name="Devon",
                   timezone="America/Los_Angeles", admin_password="never-read")
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    d = st["defaults"]
    assert d["org_name"] == "Devon Prospecting"
    assert d["org_kind"] == "personal"
    assert d["access_mode"] == "tailscale"
    assert d["public_base_url"] == "https://box.example-tailnet.ts.net"
    assert st["prefill"] == {"admin_email": "devon@example.org", "admin_name": "Devon",
                             "timezone": "America/Los_Angeles"}
    # unknown keys (and anything secret-shaped) are dropped, never echoed
    assert "never-read" not in json.dumps(st)
    # a prefill is a suggestion: nothing was stored by reading it
    assert not oc.is_set("org_name", db=store)
    assert store.get_user("devon@example.org") is None


def test_prefill_needs_the_token_and_never_beats_configured_values(env):
    store = env["app"].state.store
    _write_prefill(env, org_name="From Installer", access_mode="bogus",
                   public_base_url="not a url", admin_email="x@example.org")
    # no token: nothing leaks
    st = env["client"].get("/api/first-run/status").json()
    assert "prefill" not in st and "defaults" not in st
    oc.set("org_name", "Configured", by="t", db=store)
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["defaults"]["org_name"] == "Configured"
    assert st["defaults"]["access_mode"] == "domain"       # illegal choice ignored
    assert st["defaults"]["public_base_url"] != "not a url"  # bad origin ignored


def test_broken_prefill_does_not_block_setup(env):
    (env["tok"].parent / "setup-prefill.json").write_text("{not json")
    st = env["client"].get("/api/first-run/status", params={"token": RAW}).json()
    assert st["token_valid"] is True and st["prefill"] == {}


def test_completing_setup_deletes_the_prefill(env):
    f = _write_prefill(env, admin_email=ADMIN)
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 200, r.text
    assert not f.exists()


# --- The installer must not pre-create the admin ---------------
# The first real install wrote the admin's email into ECHO_PRIMARY_USER; with
# VULCAN_MULTI_USER=1 every Store() boot seeds that as an owner row, so the
# instance already "had an admin" with no password, /setup was closed and the
# installer printed no setup link. The admin must choose their own password.

def _install_env_lines():
    sh = (ROOT / "neo" / "install" / "install.sh").read_text()
    return {ln.split()[1]: ln.split(None, 2)[2].strip()
            for ln in sh.splitlines()
            if ln.strip().startswith("env_default ") and len(ln.split()) >= 3}


def test_installer_only_seeds_primary_from_explicit_admin_flag():
    lines = _install_env_lines()
    # --admin (dev-login path) may name the primary; the interactive
    # --admin-email answer is a /setup prefill and must never reach these.
    assert lines["ECHO_PRIMARY_USER"] == '"$ADMIN"'
    assert lines["ECHO_ADMIN_USER"] == '"$ADMIN"'


def test_wizard_stays_open_under_the_env_the_installer_writes(env, monkeypatch):
    # What install.sh writes for an interactive install: allow-list + notify
    # carry the admin email, the primary/admin user stay empty.
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ADMIN)
    monkeypatch.setenv("ECHO_OWNER_NOTIFY_EMAIL", ADMIN)
    monkeypatch.setenv("ECHO_PRIMARY_USER", "")
    monkeypatch.setenv("ECHO_ADMIN_USER", "")
    import neo.web.app as m
    c = TestClient(m.create_app(), base_url="https://testserver")  # a boot
    st = c.get("/api/first-run/status", params={"token": RAW}).json()
    assert st["open"] is True and st["token_valid"] is True


def test_complete_stores_the_admins_time_zone(env):
    r = env["client"].post("/api/first-run/complete", json=_body(timezone="America/Chicago"))
    assert r.status_code == 200, r.text
    assert env["app"].state.store.get_user_settings(ADMIN).get("timezone") == "America/Chicago"


@pytest.mark.parametrize("tz", ["Mars/Olympus", "../../etc/passwd", "A" * 80])
def test_complete_refuses_an_unknown_time_zone_before_writing(env, tz):
    r = env["client"].post("/api/first-run/complete", json=_body(timezone=tz))
    assert r.status_code == 400 and "timezone" in r.json()["fields"]
    assert env["app"].state.store.list_users() == []


# --------------------------------------------------------------------------- #
# Seat-token hygiene in the wizard (first outside install).        #
# --------------------------------------------------------------------------- #

class _Post:
    def __init__(self, status=None, exc=None):
        self.status, self.exc, self.calls = status, exc, 0

    def __call__(self, url, headers, body, timeout):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.status


def test_a_rejected_seat_token_is_a_field_error_and_nothing_is_written(env, monkeypatch):
    from neo.core import seat_token as st
    post = _Post(401)
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")
    monkeypatch.setattr(st, "_http_post", post)
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 400
    assert r.json()["fields"]["seat_token"] == st.REJECTED_MSG
    assert SEAT not in r.text
    assert env["tok"].exists()                       # wizard still open
    assert env["app"].state.store.get_user(ADMIN) is None
    assert post.calls == 1


def test_a_wrapped_seat_paste_is_cleaned_and_checked_once(env, monkeypatch):
    from neo.core import seat_token as st
    post = _Post(200)
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")
    monkeypatch.setattr(st, "_http_post", post)
    wrapped = SEAT[:30] + "\n  " + SEAT[30:]
    r = env["client"].post("/api/first-run/complete", json=_body(seat_token=wrapped))
    assert r.status_code == 200, r.text
    assert r.json()["seat_note"] is None
    assert env["app"].state.store.get_seat_token(ADMIN) == SEAT
    assert post.calls == 1                           # validated once, not twice


def test_an_unverifiable_seat_still_completes_setup_with_a_note(env, monkeypatch):
    from neo.core import seat_token as st
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")
    monkeypatch.setattr(st, "_http_post", _Post(exc=OSError("no route")))
    r = env["client"].post("/api/first-run/complete", json=_body())
    assert r.status_code == 200, r.text
    assert r.json()["seat_note"] == st.UNVERIFIED_MSG
    assert r.json()["seat_connected"] is True
