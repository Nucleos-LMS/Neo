"""The /api/vault surface behind Settings → Vault (the password manager).

What matters here is the trust boundary, not the crypto (neo/core/vault.py's
Fernet layer is exercised implicitly): entries are strictly per-user — list
never shows someone else's, a guessed id on reveal/edit/delete 404s rather
than acts — the redacted list NEVER carries a secret value, reveal is
no-store, and PATCH's keep-vs-clear contract ('' keeps a stored secret,
explicit null clears it) holds, because the edit form round-trips through it.

Hermetic: throwaway creds dir (key + flag + store all under tmp_path) and the
fake-OAuth login from test_api_reminders.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")
pytest.importorskip("cryptography")

from fastapi.testclient import TestClient  # noqa: E402

JSON = {"accept": "application/json"}
ALEX = "alex@example.com"  # the primary user (connections.is_primary default)
OTHER = "other@example.com"


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vault-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    # Provision a throwaway vault: key + flag in a tmp creds dir.
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str = ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _create_login(client, label="GitHub", password="hunter2", **extra):
    body = {"kind": "login", "label": label, "url": "https://github.com",
            "username": "alex", "password": password}
    body.update(extra)
    return client.post("/api/vault", headers=JSON, json=body)


def test_anonymous_is_refused(client):
    assert client.get("/api/vault", headers=JSON).status_code == 401
    assert _create_login(client).status_code == 401
    assert client.post("/api/vault/1/reveal", headers=JSON).status_code == 401
    assert client.delete("/api/vault/1", headers=JSON).status_code == 401


def test_create_list_is_redacted(client, app):
    _login(client, app)
    r = _create_login(client)
    assert r.status_code == 200, r.text
    entry = r.json()["entry"]
    assert entry["label"] == "GitHub"
    assert "password" not in entry and entry["has_password"] is True

    listed = client.get("/api/vault", headers=JSON).json()
    assert listed["provisioned"] is True
    assert len(listed["entries"]) == 1
    row = listed["entries"][0]
    # The redacted shape must never carry a secret value on ANY kind.
    for forbidden in ("password", "card_number", "cvv", "note", "totp_secret"):
        assert forbidden not in row


def test_reveal_returns_plaintext_no_store(client, app):
    _login(client, app)
    eid = _create_login(client).json()["entry"]["id"]
    r = client.post(f"/api/vault/{eid}/reveal", headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json()["entry"]["password"] == "hunter2"
    assert r.headers.get("cache-control") == "no-store"


def test_other_user_cannot_see_or_touch(client, app):
    _login(client, app, ALEX)
    eid = _create_login(client).json()["entry"]["id"]

    _login(client, app, OTHER)
    assert client.get("/api/vault", headers=JSON).json()["entries"] == []
    # A guessed id must 404 on every verb, never act or confirm existence.
    assert client.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 404
    assert client.patch(f"/api/vault/{eid}", headers=JSON,
                        json={"label": "mine now"}).status_code == 404
    assert client.delete(f"/api/vault/{eid}", headers=JSON).status_code == 404

    # Still intact and untouched for the owner.
    _login(client, app, ALEX)
    rows = client.get("/api/vault", headers=JSON).json()["entries"]
    assert [r["label"] for r in rows] == ["GitHub"]


def test_legacy_unowned_entry_belongs_to_primary(client, app, monkeypatch):
    # Entries written before ownership (e.g. via the terminal CLI) have no
    # owner and must surface for the PRIMARY user only.
    from neo.core import vault as vault_mod
    vault_mod.add_entry("Legacy wifi", "note", note="hunter3")  # no owner

    _login(client, app, OTHER)
    assert client.get("/api/vault", headers=JSON).json()["entries"] == []

    _login(client, app, ALEX)
    rows = client.get("/api/vault", headers=JSON).json()["entries"]
    assert [r["label"] for r in rows] == ["Legacy wifi"]


def test_patch_keep_vs_clear_secret_semantics(client, app):
    _login(client, app)
    eid = _create_login(client).json()["entry"]["id"]

    # "" on a secret field = form left blank → stored value KEPT.
    r = client.patch(f"/api/vault/{eid}", headers=JSON,
                     json={"label": "GitHub work", "password": ""})
    assert r.status_code == 200, r.text
    assert r.json()["entry"]["label"] == "GitHub work"
    full = client.post(f"/api/vault/{eid}/reveal", headers=JSON).json()["entry"]
    assert full["password"] == "hunter2"

    # A new value replaces; explicit null clears.
    client.patch(f"/api/vault/{eid}", headers=JSON, json={"password": "n3w"})
    full = client.post(f"/api/vault/{eid}/reveal", headers=JSON).json()["entry"]
    assert full["password"] == "n3w"
    client.patch(f"/api/vault/{eid}", headers=JSON, json={"password": None})
    full = client.post(f"/api/vault/{eid}/reveal", headers=JSON).json()["entry"]
    assert full["password"] == ""
    row = client.get("/api/vault", headers=JSON).json()["entries"][0]
    assert row["has_password"] is False


def test_card_redaction_and_delete(client, app):
    _login(client, app)
    r = client.post("/api/vault", headers=JSON, json={
        "kind": "card", "label": "Corp Visa", "cardholder": "Alex F",
        "card_number": "4111 1111 1111 1234", "brand": "visa",
        "exp_month": "09", "exp_year": "2029", "cvv": "123",
        "billing_zip": "00000",
    })
    assert r.status_code == 200, r.text
    entry = r.json()["entry"]
    assert entry["last4"] == "1234" and entry["has_cvv"] is True
    assert "card_number" not in entry and "cvv" not in entry

    eid = entry["id"]
    assert client.delete(f"/api/vault/{eid}", headers=JSON).json()["ok"] is True
    assert client.get("/api/vault", headers=JSON).json()["entries"] == []
    assert client.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 404


def test_validation_errors_are_400(client, app):
    _login(client, app)
    assert client.post("/api/vault", headers=JSON,
                       json={"kind": "login", "label": "  "}).status_code == 400
    assert client.post("/api/vault", headers=JSON,
                       json={"kind": "wat", "label": "x"}).status_code == 400
    eid = _create_login(client).json()["entry"]["id"]
    assert client.patch(f"/api/vault/{eid}", headers=JSON,
                        json={"label": "  "}).status_code == 400


def test_unprovisioned_vault_is_graceful(client, app, tmp_path, monkeypatch):
    # Point at an empty creds dir: list says provisioned=false (the UI shows
    # the init hint), writes 503 with the terminal command in the detail.
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "empty"))
    _login(client, app)
    r = client.get("/api/vault", headers=JSON)
    assert r.status_code == 200 and r.json()["provisioned"] is False and r.json()["entries"] == []
    command = r.json()["setup_command"]
    r = _create_login(client)
    assert r.status_code == 503 and command in r.json()["detail"]


def test_guest_gets_no_vault(client, app):
    # Guests collaborate in threads shared with them; they don't get the org's
    # tooling. connections.py already refuses them org credentials, so the
    # vault refuses to store one for them at all — every endpoint, not just
    # the writes.
    _login(client, app, OTHER)
    app.state.store.set_user_role(OTHER, "guest")
    assert client.get("/api/vault", headers=JSON).status_code == 403
    assert _create_login(client).status_code == 403
    assert client.patch("/api/vault/1", headers=JSON,
                        json={"label": "x"}).status_code == 403
    assert client.post("/api/vault/1/reveal", headers=JSON).status_code == 403
    assert client.delete("/api/vault/1", headers=JSON).status_code == 403


# ---------------------------------------------------------------------------
# SECRET_CARD save from a shared thread: a non-guest member
# the thread is shared with may save a VAULT card; the entry belongs to the
# THREAD OWNER. Host-level targets (creds_file / env) stay primary-only.
# ---------------------------------------------------------------------------

MEMBER = "val@example.com"
GUEST = "member_f@vendor.example"


def _secret_task(app, monkeypatch, target):
    import json as _json
    import time as _time
    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "_run_composer_message",
                        lambda **kw: {"user_message_id": None})
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    now = int(_time.time())
    n, _ = base.get_or_create_task(
        thread_ts=f"thr-secret-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="lab login", now=now,
        task_kind="dm_claude")
    base.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="secret",
        draft_id="sc1", now=now,
        draft_meta_json=_json.dumps({
            "title": "Test Server", "target": target,
            "fields": [{"key": "username"}, {"key": "password", "secret": True}],
        }),
    )
    return base, n


def _submit(client, n):
    return client.post(f"/api/tasks/{n}/secret/sc1", headers=JSON,
                       json={"values": {"username": "admin", "password": "pw-1"}})


VAULT_TARGET = {"kind": "vault", "label": "Test Server", "entry_kind": "login"}


def test_member_on_shared_thread_saves_vault_card_into_owner_vault(
        client, app, monkeypatch):
    base, n = _secret_task(app, monkeypatch, VAULT_TARGET)
    base.add_org_domain("example.com", added_by="test")
    base.add_invited_user(MEMBER, role="member")
    base.share_task(n, MEMBER, via="manual")
    _login(client, app, MEMBER)
    r = _submit(client, n)
    assert r.status_code == 200, r.text
    # Not the member's: their own vault stays empty ...
    assert client.get("/api/vault", headers=JSON).json()["entries"] == []
    # ... it is the thread owner's (legacy NULL-owner task = the primary).
    _login(client, app, ALEX)
    labels = [e["label"] for e in client.get("/api/vault", headers=JSON).json()["entries"]]
    assert labels == ["Test Server"]


def test_member_cannot_save_a_host_level_secret_card(client, app, monkeypatch):
    base, n = _secret_task(app, monkeypatch,
                           {"kind": "creds_file", "file": "lab_panel.json"})
    base.add_org_domain("example.com", added_by="test")
    base.add_invited_user(MEMBER, role="member")
    base.share_task(n, MEMBER, via="manual")
    _login(client, app, MEMBER)
    assert _submit(client, n).status_code == 403


def test_guest_cannot_save_even_a_vault_card(client, app, monkeypatch):
    base, n = _secret_task(app, monkeypatch, VAULT_TARGET)
    base.add_invited_user(GUEST, role="member")   # off-domain -> forced guest
    base.share_task(n, GUEST, via="manual")
    _login(client, app, GUEST)
    base.set_user_role(GUEST, "guest")
    assert _submit(client, n).status_code in (403, 404)


def test_non_member_of_thread_gets_404(client, app, monkeypatch):
    base, n = _secret_task(app, monkeypatch, VAULT_TARGET)
    _login(client, app, OTHER)
    assert _submit(client, n).status_code == 404


# --- GET /{id}/otp — the live authenticator readout ------------------------

SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # any valid base32 seed


def test_otp_anonymous_refused(client):
    assert client.get("/api/vault/1/otp", headers=JSON).status_code == 401


def test_otp_returns_rolling_code_never_the_seed(client, app):
    _login(client, app)
    eid = _create_login(client, totp_secret=SEED).json()["entry"]["id"]
    r = client.get(f"/api/vault/{eid}/otp", headers=JSON)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert len(body["code"]) == 6 and body["code"].isdigit()
    assert body["period"] == 30
    assert 0 < body["expires_in"] <= 30
    # The ephemeral code rides alone: no seed, nothing else secret.
    assert "totp_secret" not in r.text
    assert SEED not in r.text
    assert r.headers["cache-control"] == "no-store"


def test_otp_without_seed_is_400(client, app):
    _login(client, app)
    eid = _create_login(client).json()["entry"]["id"]  # no totp_secret
    r = client.get(f"/api/vault/{eid}/otp", headers=JSON)
    assert r.status_code == 400
    assert r.json()["error"] == "no_totp"


def test_otp_on_someone_elses_entry_404s(client, app):
    _login(client, app)
    eid = _create_login(client, totp_secret=SEED).json()["entry"]["id"]
    _login(client, app, OTHER)
    assert client.get(f"/api/vault/{eid}/otp", headers=JSON).status_code == 404


# --- "Use <entry> on <host> from now on?" -------------------
# One login, several sites (a GitHub account also signs in to a GitHub
# Enterprise host; an M365 admin also works on a tenant's custom domain).
# The pane asks once and then remembers: POST /api/vault/{id}/sites.


def test_add_site_stores_the_origin_once_and_stays_redacted(client, app):
    _login(client, app, ALEX)
    eid = _create_login(client).json()["entry"]["id"]
    url = f"/api/vault/{eid}/sites"
    # a full sign-in URL with a one-time token: only the ORIGIN is kept
    r = client.post(url, headers=JSON,
                    json={"url": "https://Git.Example.com/login?token=SECRET123#x"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["added"] is True
    assert body["entry"]["urls"] == ["https://git.example.com"]
    assert "SECRET123" not in r.text
    for forbidden in ("password", "totp_secret", "note"):
        assert forbidden not in body["entry"]
    # the same host again (any path / case / default port) is not a duplicate
    for again in ("https://git.example.com/other", "git.example.com",
                  "https://GIT.example.com:443/"):
        r = client.post(url, headers=JSON, json={"url": again})
        assert r.status_code == 200 and r.json()["added"] is False, (again, r.text)
    # the entry's own primary url counts as known
    r = client.post(url, headers=JSON, json={"url": "https://github.com/settings"})
    assert r.json()["added"] is False
    # a different port IS a different site
    r = client.post(url, headers=JSON, json={"url": "https://git.example.com:8443/"})
    assert r.json()["added"] is True
    rows = client.get("/api/vault", headers=JSON).json()["entries"]
    assert rows[0]["urls"] == ["https://git.example.com", "https://git.example.com:8443"]
    assert "password" not in rows[0]


def test_add_site_rejects_non_owners_and_bad_urls(client, app):
    _login(client, app, ALEX)
    eid = _create_login(client).json()["entry"]["id"]
    note = client.post("/api/vault", headers=JSON, json={
        "kind": "note", "label": "wifi", "note": "pw"}).json()["entry"]["id"]
    for bad in ("", "javascript:alert(1)", "file:///etc/passwd", "ftp://x.com", "https://"):
        r = client.post(f"/api/vault/{eid}/sites", headers=JSON, json={"url": bad})
        assert r.status_code == 400, (bad, r.text)
    r = client.post(f"/api/vault/{note}/sites", headers=JSON, json={"url": "https://a.com"})
    assert r.status_code == 400

    _login(client, app, OTHER)
    r = client.post(f"/api/vault/{eid}/sites", headers=JSON, json={"url": "https://evil.example"})
    assert r.status_code == 404
    _login(client, app, ALEX)
    rows = client.get("/api/vault", headers=JSON).json()["entries"]
    assert [r.get("urls") for r in rows if r["id"] == eid] == [[]]


def test_add_site_anonymous_refused_and_patch_cannot_smuggle_urls(client, app):
    assert client.post("/api/vault/1/sites", headers=JSON,
                       json={"url": "https://a.com"}).status_code == 401
    _login(client, app, ALEX)
    eid = _create_login(client).json()["entry"]["id"]
    r = client.patch(f"/api/vault/{eid}", headers=JSON, json={"urls": "https://x.com/?t=1"})
    assert r.status_code == 200
    assert r.json()["entry"]["urls"] == []
