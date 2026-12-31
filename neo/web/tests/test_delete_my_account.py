"""Settings > Delete my account: only yourself, only with proof, and then
nothing of yours is left and nothing of anybody else's is touched."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from itsdangerous import TimestampSigner
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import deleted_accounts as da  # noqa: E402
from neo.core import passwords as pw  # noqa: E402
from neo.web import account_deletion as ad  # noqa: E402

BOSS, PAT, KIM, GUS = ("boss@example.net", "pat@example.net", "kim@example.net",
                       "guest@elsewhere.test")
GOOD = "correct horse battery"
SECRET = "test-secret-do-not-use"
GO = {"confirm": "DELETE", "password": GOOD}


@pytest.fixture
def app(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    for k in ("ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS", "VULCAN_ALLOWED_DOMAINS",
              "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    from neo.core import web_sessions as ws
    ws._ended.clear()
    ws._cutoffs.clear()
    monkeypatch.setattr(ad, "start", lambda store, did: ad.run(store, did, grace=0))
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    for email, role in ((BOSS, "super_admin"), (PAT, "member"), (KIM, "member"), (GUS, "guest")):
        s.upsert_user(email, email.split("@")[0].title(), "invite")
        s.set_user_role(email, role)
        pw.set_password(email, GOOD, db=s)
    return a


def _browser(app, cookie=None):
    c = TestClient(app, base_url="https://testserver")
    if cookie:
        c.cookies.set("vulcan_session", cookie, domain="testserver.local")
    return c


def _signin(app, email=PAT):
    c = _browser(app)
    r = c.post("/auth/password/login", json={"email": email, "password": GOOD})
    assert r.status_code == 200, r.text
    return c


def _craft(sess):
    return TimestampSigner(SECRET).sign(base64.b64encode(json.dumps(sess).encode())).decode()


def _sso(app, email=PAT, ago=0, **mark):
    """A browser signed in with Google ``ago`` seconds ago."""
    who = {"email": email, "name": email, "provider": "google", "user_id": "x",
           "role": "member", "sid": f"sid-{email.split('@')[0]}.{int((time.time() - ago) * 1000):x}", **mark}
    return _browser(app, _craft({"user": who, "accounts": [who]}))


def _no_password(app, *emails):
    for e in emails:
        pw.clear_password(e, db=app.state.store)


def _db(app):
    c = sqlite3.connect(app.state.store.db_path)
    c.row_factory = sqlite3.Row
    return c


def _task(app, n, owner, message="a thread"):
    s = app.state.store
    num, _ = s.get_or_create_task(
        thread_ts=f"web-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=message, now=int(time.time()),
        task_kind="dm_claude", owner_email=owner)
    return num


def _delete(app, email=PAT):
    r = _signin(app, email).post("/api/me/account/delete", json=GO)
    assert r.status_code == 200, r.text
    return r


# --- proof ------------------------------------------------------------------

def test_nothing_happens_without_the_word_and_the_password(app):
    c = _signin(app)
    for body, status, code in (
        ({"password": GOOD}, 400, "confirm_wrong"),
        ({"confirm": "delete", "password": GOOD}, 400, "confirm_wrong"),
        ({"confirm": "DELETE"}, 403, "password_wrong"),
        ({"confirm": "DELETE", "password": "nope"}, 403, "password_wrong"),
        ({"confirm": "DELETE", "password": {"a": 1}}, 403, "password_wrong"),
    ):
        r = c.post("/api/me/account/delete", json=body)
        assert (r.status_code, r.json()["error"]) == (status, code), body
    assert app.state.store.get_user(PAT) and c.get("/api/me").status_code == 200


def test_guessing_the_password_here_is_limited(app):
    c = _signin(app)
    codes = [c.post("/api/me/account/delete", json={"confirm": "DELETE", "password": "x"})
             .status_code for _ in range(30)]
    assert 429 in codes
    assert c.post("/api/me/account/delete", json=GO).status_code == 429
    assert app.state.store.get_user(PAT)


def test_without_a_password_a_recent_sign_in_is_the_proof(app):
    _no_password(app, PAT)
    old = _sso(app, ago=3600)
    assert old.get("/api/me/account/deletion").json()["proof"] == "sign_in_again"
    r = old.post("/api/me/account/delete", json={"confirm": "DELETE"})
    assert (r.status_code, r.json()["error"]) == (403, "sign_in_again")
    assert app.state.store.get_user(PAT)
    fresh = _sso(app, ago=60)
    assert fresh.get("/api/me/account/deletion").json()["proof"] == "recent"
    assert fresh.post("/api/me/account/delete", json={"confirm": "DELETE"}).status_code == 200
    assert not app.state.store.get_user(PAT)


def test_a_session_of_unknown_age_is_not_recent(app):
    _no_password(app, PAT)
    who = {"email": PAT, "name": PAT, "provider": "google", "user_id": "x", "role": "member"}
    c = _browser(app, _craft({"user": who, "accounts": [who]}))
    assert c.get("/api/me/account/deletion").json()["proof"] == "sign_in_again"


def test_a_future_sign_in_time_is_not_recent(app):
    _no_password(app, PAT)
    assert _sso(app, ago=-9999).post("/api/me/account/delete",
                                     json={"confirm": "DELETE"}).status_code == 403


# --- only yourself ----------------------------------------------------------

def test_naming_somebody_else_does_nothing(app):
    c = _signin(app)
    r = c.post(f"/api/me/account/delete?email={KIM}",
               json={**GO, "email": KIM, "user": KIM, "user_id": KIM})
    assert r.status_code == 200
    assert not app.state.store.get_user(PAT)
    assert app.state.store.get_user(KIM) and _signin(app, KIM).get("/api/me").status_code == 200


def test_signed_out_and_machine_sessions_are_refused(app):
    assert _browser(app).get("/api/me/account/deletion").status_code == 401
    assert _browser(app).post("/api/me/account/delete", json=GO).status_code == 401
    for mark in ({"_turn_token": 7}, {"_turn_token": 7, "_job_cred": "j"}):
        c = _sso(app, **mark)
        assert c.get("/api/me/account/deletion").status_code in (401, 403)
        assert c.post("/api/me/account/delete", json=GO).status_code in (401, 403)
    assert app.state.store.get_user(PAT)


def test_a_turn_token_is_stopped_at_the_door():
    from neo.web.turn_auth import HUMAN_TAP_ROUTES
    for m, p in (("GET", "/api/me/account/deletion"), ("POST", "/api/me/account/delete")):
        assert any(x in ("*", m) and rx.match(p) for x, rx in HUMAN_TAP_ROUTES)


def test_a_plain_form_post_is_refused(app):
    r = _signin(app).post("/api/me/account/delete", data=GO)
    assert r.status_code == 415 and app.state.store.get_user(PAT)


# --- owners -----------------------------------------------------------------

def test_the_last_owner_cannot_leave_until_there_is_another(app):
    from neo.core import org_config
    s = app.state.store
    c = _signin(app, BOSS)
    if not org_config.primary_user_email(db=s):
        assert c.get("/api/me/account/deletion").json()["blocked"] in ("last_owner", "main_owner")
    r = c.post("/api/me/account/delete", json=GO)
    assert (r.status_code, r.json()["error"]) == (409, "ownership_first")
    assert s.get_user(BOSS) and c.get("/api/me").status_code == 200
    assert not da.history(s)


def _two_owners(app, monkeypatch):
    s = app.state.store
    monkeypatch.setattr(ad, "_primary", lambda store: "")
    with s._conn() as c:
        c.execute("UPDATE users SET is_primary = 0, last_seen_at = 1")
    s.set_user_role(KIM, "super_admin")


def test_an_owner_can_leave_when_another_stays_and_then_that_one_cannot(app, monkeypatch):
    _two_owners(app, monkeypatch)
    _delete(app, BOSS)
    r = _signin(app, KIM).post("/api/me/account/delete", json=GO)
    assert (r.status_code, r.json()["reason"]) == (409, "last_owner")


def test_an_invited_owner_who_never_came_does_not_count(app, monkeypatch):
    _two_owners(app, monkeypatch)
    with app.state.store._conn() as c:
        c.execute("UPDATE users SET last_seen_at = NULL WHERE email = ?", (KIM,))
    with pytest.raises(ad.Blocked):
        ad.begin(app.state.store, BOSS)


def test_two_last_owners_at_the_same_moment(app, monkeypatch):
    import threading
    _two_owners(app, monkeypatch)
    out, gate = [], threading.Barrier(2)

    def go(e):
        gate.wait()
        try:
            ad.begin(app.state.store, e)
            out.append("gone")
        except ad.Blocked:
            out.append("kept")
    ts = [threading.Thread(target=go, args=(e,)) for e in (BOSS, KIM)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == ["gone", "kept"]


# --- sign-in afterwards -----------------------------------------------------

def test_every_device_is_signed_out_and_the_password_is_dead(app):
    phone, laptop = _signin(app), _signin(app)
    copied = laptop.cookies["vulcan_session"]
    assert phone.post("/api/me/account/delete", json=GO).status_code == 200
    for c in (phone, laptop, _browser(app, copied)):
        assert c.get("/api/me").status_code == 401
    r = _browser(app).post("/auth/password/login", json={"email": PAT, "password": GOOD})
    assert r.status_code == 401
    assert _signin(app, KIM).get("/api/me").status_code == 200


def test_an_open_domain_is_no_way_back(app, monkeypatch):
    s = app.state.store
    monkeypatch.setenv("VULCAN_ALLOWED_DOMAINS", "example.net")
    _delete(app)
    assert not s.email_allowed_by_db(PAT)
    with pytest.raises(da.AccountDeleted):
        s.upsert_user(PAT, "Pat", "google")
    assert s.get_user(PAT) is None


def test_an_invitation_is_and_starts_empty(app):
    s = app.state.store
    _task(app, 1, PAT)
    _delete(app)
    s.add_invited_user(PAT)
    assert s.email_allowed_by_db(PAT) and s.get_user(PAT)
    s.upsert_user(PAT, "Pat", "google")
    assert not da.refused(s, PAT)
    with _db(app) as c:
        assert not c.execute("SELECT 1 FROM tasks WHERE owner_email = ?", (PAT,)).fetchone()
        assert not c.execute("SELECT 1 FROM deleted_accounts").fetchone()
    # and the second pass leaves the new account alone
    _task(app, 2, PAT)
    did = da.open_deletions(s)[0]["id"]
    ad.run(s, did, grace=0)
    assert s.get_user(PAT) and da.get(s, did)["state"] == "done"
    with _db(app) as c:
        assert c.execute("SELECT 1 FROM tasks WHERE owner_email = ?", (PAT,)).fetchone()


def test_others_signed_in_on_the_same_browser_stay(app):
    c = _signin(app, KIM)
    assert c.post("/auth/password/login", json={"email": PAT, "password": GOOD}).status_code == 200
    r = c.post("/api/me/account/delete", json=GO)
    assert r.json() == {"ok": True, "active": KIM}
    me = c.get("/api/me")
    assert me.status_code == 200 and KIM in me.text and PAT not in me.text


@pytest.mark.parametrize("role,stays", [("member", False), ("super_admin", True)])
def test_a_login_named_like_a_server_secret_never_becomes_one(app, role, stays):
    from neo.core import app_secrets, vault
    name, spec = next(iter(app_secrets.SYSTEM_SECRETS.items()))
    app.state.store.set_user_role(PAT, role)
    vault.add_entry(spec["label"], vault.KIND_LOGIN, password="pats", owner=PAT)
    assert app_secrets.get(name) == ("pats" if stays else "")
    assert _signin(app).post("/api/me/account/delete", json=GO).status_code == 200
    # The one a super admin saved keeps the server going; a member's is gone.
    assert app_secrets.get(name) == ("pats" if stays else "")
    assert len(vault.list_entries()) == int(stays)


# --- threads, apps, the rest ------------------------------------------------

def _fill(app, tmp_path):
    """Pat's things, Kim's things, and things between them."""
    from neo.core import reminders, vault
    from neo.domain import org_apps
    s = app.state.store
    t = {"mine": _task(app, 1, PAT), "shared": _task(app, 2, PAT),
         "guest": _task(app, 3, PAT), "kims": _task(app, 4, KIM)}
    s.share_task(t["shared"], GUS, shared_by=PAT)
    s.share_task(t["shared"], KIM, shared_by=PAT)
    s.share_task(t["guest"], GUS, shared_by=PAT)
    s.share_task(t["kims"], PAT, shared_by=KIM)
    with s._conn() as c:
        c.execute("UPDATE tasks SET self_driving = 1 WHERE task_number = ?", (t["shared"],))
        for n in t.values():
            for who, text in ((PAT, "from pat"), (KIM, "from kim")):
                c.execute("INSERT INTO vulcan_thread_messages (task_number, author,"
                          " source, kind, body, created_at) VALUES (?, ?, 'web', 'text', ?, 1)",
                          (n, who, text))
    for who in (PAT, KIM):
        reminders.schedule(s, user_email=who, text=f"for {who}", at_epoch=int(time.time()) + 9999,
                           tz="UTC", task_number=t["shared"])
        vault.add_entry(label="Site", kind="login", username=who, password="hunter2", owner=who)
        d = tmp_path / "creds" / "users" / who
        d.mkdir(parents=True)
        (d / "oauth_tokens_x.json").write_text("{}")
    for slug, who in (("pat_alone", PAT), ("pat_kim", PAT), ("pat_shared", PAT), ("kim_app", KIM)):
        org_apps.add_app({"slug": slug, "display_name": slug, "kind": "app", "identity_mode": "personal"}, created_by=who)
    org_apps.add_owner("pat_kim", KIM, actor=PAT)
    org_apps.share_app("pat_shared", KIM, actor=PAT)
    org_apps.share_app("kim_app", PAT, actor=KIM)
    return t


def test_what_goes_what_is_handed_over_and_what_stays(app, tmp_path):
    from neo.core import vault
    from neo.domain import org_apps
    s = app.state.store
    t = _fill(app, tmp_path)
    c = _signin(app)
    p = c.get("/api/me/account/deletion").json()
    assert p["email"] == PAT and p["blocked"] is None and p["proof"] == "password"
    n = p["counts"]
    assert (n["threads"], n["threads_handed_over"]) == (2, 1)
    assert (n["apps"], n["apps_handed_over"]) == (1, 2)
    assert (n["reminders"], n["saved_logins"], n["connections"]) == (1, 1, 1)
    assert s.get_user(PAT), "looking changes nothing"

    assert c.post("/api/me/account/delete", json=GO).status_code == 200
    d = da.open_deletions(s)[0]
    assert d["state"] == "settling", "every step went through"
    for k, v in n.items():
        assert d["counts"].get(k, 0) == v or k == "devices", k

    assert s.get_task(t["mine"]) is None and s.get_task(t["guest"]) is None
    kept = s.get_task(t["shared"])
    assert kept["owner_email"] == KIM and not kept["self_driving"]
    assert s.get_task(t["kims"])["owner_email"] == KIM
    with _db(app) as db:
        said = {(r["author"], r["body"]) for r in db.execute(
            "SELECT author, body FROM vulcan_thread_messages WHERE task_number IN (?, ?)",
            (t["shared"], t["kims"]))}
        assert said == {("Former member", "from pat"), (KIM, "from kim")}
        assert [r[0] for r in db.execute("SELECT user_email FROM reminders")] == [KIM]
        assert {r[0] for r in db.execute("SELECT email FROM task_shares")} == {GUS}
    assert [e["username"] for e in vault.list_entries()] == [KIM]
    assert not (tmp_path / "creds" / "users" / PAT).exists()
    assert (tmp_path / "creds" / "users" / KIM / "oauth_tokens_x.json").exists()
    assert org_apps.get_spec("pat_alone") is None and org_apps.get_spec("kim_app")
    assert org_apps._owner_of("pat_kim") == KIM and org_apps._owner_of("pat_shared") == BOSS


def _person_columns(c):
    for (n,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for r in c.execute(f'PRAGMA table_info("{n}")').fetchall():
            yield n, r[1]


def test_the_address_is_nowhere_in_the_database_afterwards(app, tmp_path):
    s = app.state.store
    _fill(app, tmp_path)
    _delete(app)
    did = da.open_deletions(s)[0]["id"]
    assert ad.run(s, did, grace=0)
    left = []
    with _db(app) as c:
        for n, col in _person_columns(c):
            try:
                if c.execute(f'SELECT 1 FROM "{n}" WHERE instr(lower(CAST("{col}" AS TEXT)), ?)',
                             (PAT,)).fetchone():
                    left.append(f"{n}.{col}")
        # full-text shadow tables cannot all be read this way
            except sqlite3.OperationalError:
                pass
    # Kept 12 h more so that already issued app tokens stay dead.
    assert [x for x in left if not x.startswith("app_token_revocations")] == []
    rec = da.get(s, did)
    assert rec["state"] == "done" and rec["finished_at"] and rec["people"] == {"emails": []}
    assert PAT not in json.dumps(rec) and rec["counts"]["threads"] == 2


def test_a_new_table_naming_a_person_has_to_be_thought_about(app):
    """Every address column is deleted with the person or loses the name."""
    with _db(app) as c:
        cols = {(n, col) for n, col in _person_columns(c)
                if "_fts" not in n and not n.startswith("sqlite_")}
    missed = [f"{n}.{col}" for n, col in sorted(cols)
              if ("email" in col.lower() or col.lower() in ("owner", "requester", "author"))
              and n not in ad.SPECIAL and n not in ad.DELETE_ROWS
              and not ad.names_a_person(col)]
    assert missed == []
    tables = {n for n, _ in cols}
    have = {n: {c for t, c in cols if t == n} for n in tables}
    wrong = [f"{t}.{col}" for t, cs in ad.DELETE_ROWS.items() if t in have
             for col in cs if col not in have[t]]
    assert wrong == [], "a renamed column would be skipped silently"


def test_a_cut_short_clean_up_carries_on(app, tmp_path, monkeypatch):
    s = app.state.store
    t = _fill(app, tmp_path)
    did = ad.begin(s, PAT)
    real = ad._step_threads
    monkeypatch.setattr(ad, "_step_threads", lambda *a: 1 / 0)
    assert ad.resume(s) == 1
    assert da.get(s, did)["state"] == "deleting" and s.get_task(t["mine"])
    monkeypatch.setattr(ad, "_step_threads", real)
    assert ad.resume(s) == 1
    assert da.get(s, did)["state"] == "settling" and s.get_task(t["mine"]) is None
    assert ad.resume(s) == 0, "the second pass waits"
    with s._conn() as c:
        c.execute("UPDATE account_deletions SET swept_at = 1")
    late = _task(app, 9, PAT)
    assert ad.resume(s) == 1 and s.get_task(late) is None
    assert da.get(s, did)["state"] == "done" and ad.resume(s) == 0


def test_a_login_alias_goes_too_but_not_an_account_of_its_own(app):
    s = app.state.store
    s.add_alias("pat.alias@example.net", PAT)
    with s._conn() as c:
        c.execute("INSERT OR REPLACE INTO user_aliases (alias, canonical, source, added_at)"
                  " VALUES (?, ?, 'manual', 1)", (KIM, PAT))
    _delete(app)
    assert da.refused(s, "pat.alias@example.net")
    assert s.get_user(KIM) and not da.refused(s, KIM)


def test_odd_addresses_never_point_at_shared_folders(app):
    for e in ("..", ".", "a/b@example.net", "../../x@example.net"):
        assert ad._conn_dirs({"emails": [e]}) == [] or all(
            d.parent.name == "users" and "/" not in e for d in ad._conn_dirs({"emails": [e]}))


def test_the_sign_in_page_says_the_account_was_deleted(app):
    c = TestClient(app)
    assert "Your account was deleted" in c.get("/login?manual=1&deleted=1").text
    assert "Your account was deleted" not in c.get("/login?manual=1").text
