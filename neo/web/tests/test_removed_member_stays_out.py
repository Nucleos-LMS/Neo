"""A removed member does not walk back in through an allowed email domain.

Being removed used to delete only the row; the next Google or Microsoft
sign-in from an allowed domain made a new one. Now only an admin inviting
them back does. People who were never removed are not affected. Real app,
invented addresses, throwaway database."""
import os
import sqlite3
import stat
import threading
import time
from types import SimpleNamespace

import pytest
from itsdangerous import TimestampSigner
from starlette.testclient import TestClient

from neo.core import passwords as pw
from neo.web import native_auth

ANN, PAT, NEW = "ann@corp-a.example", "pat@corp-a.example", "new@corp-a.example"
ALIAS = "pat.p@corp-a.example"
GOOD = "correct horse battery"
SECRET = "test-secret-do-not-use"
TID = "11111111-2222-3333-4444-555555555555"
OURS = {"corp-a.example"}


class _Client:
    def __init__(self, info):
        self.info, self.server_metadata = info, {}

    async def authorize_access_token(self, request, **k):
        return {"userinfo": dict(self.info), "access_token": "x"}


@pytest.fixture(params=["org-domain", "env-domain", "env-email"])
def app(request, monkeypatch, tmp_path):
    return _make(monkeypatch, tmp_path, request.param)


@pytest.fixture
def one(monkeypatch, tmp_path):
    return _make(monkeypatch, tmp_path, "org-domain")


def _make(monkeypatch, tmp_path, how):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    for k in ("NEO_PRIMARY_USER", "ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS",
              "VULCAN_ALLOWED_DOMAINS", "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID",
              "MICROSOFT_TENANT_ID"):       # a pinned tenant refuses these sign-ins
        monkeypatch.delenv(k, raising=False)
    if how == "env-domain":
        monkeypatch.setenv("VULCAN_ALLOWED_DOMAINS", "corp-a.example")
    if how == "env-email":
        monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ",".join((ANN, PAT, NEW, ALIAS)))
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    import neo.web.app as m
    import neo.web.routes.auth as auth
    monkeypatch.setattr(auth, "_persist_ms_graph_token", lambda *a, **k: None)
    # Microsoft's answer to "whose domain is this"; the rule itself runs.
    from neo.web import ms_tenant
    monkeypatch.setattr(ms_tenant, "owner_of",
                        lambda domain: TID if domain in OURS else "")
    a = m.create_app()
    s = a.state.store
    if how == "org-domain":
        s.add_org_domain("corp-a.example")
    for email, role in ((ANN, "super_admin"), (PAT, "member")):
        s.upsert_user(email, email.split("@")[0], "google")
        s.set_user_role(email, role)
        pw.set_password(email, GOOD, db=s)
    return a


def _browser(app):
    return TestClient(app, base_url="https://testserver")


def _sso(app, email, provider="google", c=None, name=None):
    app.state.oauth = SimpleNamespace(
        create_client=lambda _n: _Client(
            {"email": email, "name": name or email.split("@")[0], "tid": TID}))
    c = c or _browser(app)
    return c, c.get(f"/auth/{provider}/callback?code=x", follow_redirects=False)


def _is_in(c):
    return c.get("/api/me").status_code == 200


def _admin(app):
    c = _browser(app)
    assert c.post("/auth/password/login",
                  json={"email": ANN, "password": GOOD}).status_code == 200
    return c


def _remove(app, email=PAT):
    r = _admin(app).delete(f"/api/org/members/{email}")
    assert r.status_code == 200, r.text
    assert app.state.store.get_user(email) is None


def _invite(app, email=PAT, role="member"):
    r = _admin(app).post("/api/org/members", json={"email": email, "role": role})
    assert r.status_code == 200, r.text
    return r


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_removed_then_signing_in_is_refused(app, provider):
    c, r = _sso(app, PAT, provider)
    assert r.status_code == 302 and _is_in(c)           # worked before
    _remove(app)
    for email in (PAT, PAT.upper()):
        c, r = _sso(app, email, provider)
        assert r.status_code == 403 and not _is_in(c)
    assert app.state.store.get_user(PAT) is None


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_people_who_were_never_removed_get_in(app, provider):
    _remove(app)
    for email in (ANN, NEW):
        c, r = _sso(app, email, provider)
        assert r.status_code == 302 and _is_in(c), email


def test_invited_back_by_an_admin_gets_in_again(app):
    _remove(app)
    _invite(app)
    c, r = _sso(app, PAT)
    assert r.status_code == 302 and _is_in(c)
    _remove(app)                                        # and out once more
    c, r = _sso(app, PAT)
    assert r.status_code == 403 and not _is_in(c)


def test_other_sign_in_addresses_of_the_removed_person(one):
    s = one.state.store
    s.add_alias(ALIAS, PAT, source="self-link")
    c, r = _sso(one, ALIAS)
    assert r.status_code == 302 and _is_in(c)
    _remove(one)
    for email in (ALIAS, PAT):
        c, r = _sso(one, email)
        assert r.status_code == 403 and not _is_in(c), email
    _invite(one)
    for email in (ALIAS, PAT):
        c, r = _sso(one, email)
        assert r.status_code == 302 and _is_in(c), email


def test_removing_a_duplicate_row_does_not_lock_the_person_out(one):
    s = one.state.store
    s.upsert_user(ALIAS, "pat", "google")
    s.add_alias(ALIAS, PAT, source="self-link")
    _remove(one, ALIAS)
    c, r = _sso(one, ALIAS)
    assert r.status_code == 302 and c.get("/api/me").json()["email"] == PAT


def test_a_dev_link_is_refused_too(app):
    _remove(app)
    tok = TimestampSigner(SECRET, salt="dev-login").sign(PAT.encode()).decode()
    c = _browser(app)
    r = c.get(f"/auth/dev-login?token={tok}", follow_redirects=False)
    assert r.status_code == 403 and not _is_in(c)


def test_a_phone_app_code_minted_before_the_removal(one):
    row = one.state.store.get_user(PAT)
    nonce = native_auth.new_nonce()
    code = native_auth.mint_code({"email": PAT, "name": "pat", "provider": "google",
                                  "user_id": row["id"], "role": "member"}, nonce)
    assert code
    _remove(one)
    import neo.web.routes.auth as auth
    c = _browser(one)
    real = native_auth.redeem_code
    auth._native_auth.redeem_code = lambda cd, n: real(cd, nonce)
    try:
        r = c.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    finally:
        auth._native_auth.redeem_code = real
    assert r.status_code in (302, 403) and not _is_in(c)
    assert one.state.store.get_user(PAT) is None


@pytest.mark.parametrize("path", ["sso", "password"])
def test_removed_while_the_sign_in_is_running(one, monkeypatch, path):
    """The gate said yes, then the admin's removal landed."""
    s = one.state.store
    real, done = s.upsert_user, threading.Event()
    admin = _admin(one)

    def late(email, *a, **k):
        if email == PAT and not done.is_set():
            done.set()
            assert admin.delete(f"/api/org/members/{PAT}").status_code == 200
        return real(email, *a, **k)
    monkeypatch.setattr(s, "upsert_user", late)
    if path == "sso":
        c, r = _sso(one, PAT)
    else:
        c = _browser(one)
        r = c.post("/auth/password/login", json={"email": PAT, "password": GOOD})
    assert done.is_set() and r.status_code in (302, 401, 403)
    assert not _is_in(c) and s.get_user(PAT) is None


def test_a_colleague_sharing_a_thread_does_not_bring_them_back(one):
    s = one.state.store
    _remove(one)
    s.share_task(1, PAT, shared_by="kim@corp-a.example", invite=True)
    assert s.get_user(PAT) is None
    s.share_task(1, NEW, shared_by="kim@corp-a.example", invite=True)
    assert s.get_user(NEW) is not None


def test_slack_treats_them_as_an_outsider(one, monkeypatch):
    """What Slack asks: a row, or an address the org lets in."""
    s = one.state.store
    assert s.email_allowed_by_db(PAT) and s.email_allowed_by_db(NEW)
    _remove(one)
    assert not s.email_allowed_by_db(PAT) and s.email_allowed_by_db(NEW)


def test_slack_does_not_remember_a_member_for_ever(one, monkeypatch):
    from neo.channels.slack import bot
    s = one.state.store
    monkeypatch.setattr(bot, "store", s)
    monkeypatch.setattr(bot, "_MEMBER_CACHE", {})
    client = SimpleNamespace(users_info=lambda user: {"user": {"profile": {"email": PAT}}})
    assert bot._is_org_member(client, "U1")
    _remove(one)
    assert not bot._is_org_member(client, "U1")         # at once, not in five minutes


def test_mail_from_them_does_not_make_them_a_member_again(one):
    from neo.core.removed_members import MemberRemoved
    _remove(one)
    with pytest.raises(MemberRemoved):
        one.state.store.add_invited_user(PAT, role="member")   # what the email channel calls
    assert one.state.store.get_user(PAT) is None


def test_a_sign_up_code_does_not_bring_them_back(one, monkeypatch):
    from neo.core import personal_accounts as pa
    s = one.state.store
    _remove(one)
    monkeypatch.setattr(pa, "signup_enabled", lambda *a, **k: True)
    monkeypatch.setattr(pa, "_check_may_use_code", lambda *a, **k: None)
    with pa._conn(s) as c:
        for e in (PAT, NEW):
            c.execute("INSERT INTO personal_signup_codes (identifier, kind, code_hash, "
                      "salt, created_at, expires_at) VALUES (?, 'email', ?, 'x', 0, ?)",
                      (e, pa._hash("x", e, "123456"), 4102444800))
    with pytest.raises(pa.SignupError):
        pa.verify_code(PAT, "123456", store=s)
    assert s.get_user(PAT) is None
    assert pa.verify_code(NEW, "123456", store=s)["created"]


def test_an_admin_invite_from_the_invites_page_counts(one):
    from neo.core import personal_accounts as pa
    _remove(one)
    pa.create_invite(by=ANN, email=PAT, store=one.state.store)
    c, r = _sso(one, PAT)
    assert r.status_code == 302 and _is_in(c)


def test_the_installer_can_always_put_an_admin_back(one):
    _remove(one)
    one.state.store.upsert_user(PAT, "pat", "installer")
    c, r = _sso(one, PAT)
    assert r.status_code == 302 and _is_in(c)


def test_a_database_that_cannot_be_read_refuses_but_a_missing_one_does_not(tmp_path):
    from neo.core import removed_members as rm
    gone = SimpleNamespace(db_path=tmp_path / "none.db")
    assert rm.refused(gone, PAT) is False
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.Error):
        rm.refused(SimpleNamespace(db_path=bad), PAT)


def test_the_list_holds_no_address(one):
    _remove(one)
    c = sqlite3.connect(one.state.store.db_path)
    try:
        rows = c.execute("SELECT * FROM removed_members").fetchall()
    finally:
        c.close()
    assert len(rows) == 1 and "pat" not in str(rows).lower()


# --- Slack: the lists that let somebody in by their id ------------------------
@pytest.mark.parametrize("how", ["allowlist", "allow-all", "owner"])
def test_a_removed_member_on_a_slack_list_is_refused_at_once(one, monkeypatch, how):
    from neo.channels.slack import access
    access.reset()
    asked = []

    def info(user):
        asked.append(user)
        return {"user": {"profile": {"email": {"U1": PAT, "U2": NEW}[user]}}}
    client = SimpleNamespace(users_info=info)
    monkeypatch.setattr(access, "allow_all", lambda: how == "allow-all")
    kw = {"allowlist": {"U1", "U2"} if how == "allowlist" else set(),
          "owners": {"U1", "U2"} if how == "owner" else set(),
          "db_path": str(one.state.store.db_path)}
    assert access.decide(client, "U1", **kw) == (True, how)
    assert not asked                                    # nobody was ever removed
    _remove(one)
    assert access.decide(client, "U1", **kw) == (False, "removed from Neo")
    assert access.decide(client, "U2", **kw) == (True, how)
    _invite(one)
    assert access.decide(client, "U1", **kw) == (True, how)


def test_slack_not_telling_the_address_locks_nobody_out(one):
    from neo.channels.slack import access
    access.reset()
    _remove(one)
    kw = {"allowlist": {"U1"}, "db_path": str(one.state.store.db_path)}

    def boom(user):
        raise RuntimeError("missing_scope")
    for info in (boom, lambda user: {"user": {"profile": {}}}):
        assert access.decide(SimpleNamespace(users_info=info), "U1", **kw)[0]
    assert access.decide(None, "U1", **kw)[0]


# --- their Slack id goes on the list with them -------------------------------
def _slack(monkeypatch, app, ids, says):
    """The bot can look people up: ``ids`` address -> id, ``says`` id -> address."""
    from neo.channels.slack import access, slack_api
    access.reset()

    def lookup(email):
        if email not in ids:
            raise RuntimeError("users_not_found")
        return {"user": {"id": ids[email]}}

    def info(user):
        if says.get(user) is None:
            raise RuntimeError("missing_scope")
        return {"user": {"profile": {"email": says[user]}}}
    client = SimpleNamespace(users_lookupByEmail=lookup, users_info=info)
    monkeypatch.setattr(slack_api, "bot_token", lambda: "invented")
    monkeypatch.setattr(slack_api, "_client", lambda: client)

    def ask(uid):
        access._email_cache.clear()
        return access.decide(client, uid, allowlist={"U1", "U2"},
                             db_path=str(app.state.store.db_path))[0]
    return ask


@pytest.mark.parametrize("now", ["pat.new@elsewhere.test", "", None])
def test_a_new_slack_address_does_not_let_a_removed_person_in(one, monkeypatch, now):
    says = {"U1": PAT, "U2": NEW}
    ask = _slack(monkeypatch, one, {PAT: "U1"}, says)
    _remove(one)
    says["U1"] = now
    assert not ask("U1")
    says["U2"] = now                                    # nobody else pays for it
    assert ask("U2")
    kept = str(_sql(one, "SELECT who, person FROM removed_slack"))
    assert "U1" not in kept and PAT not in kept and kept.count(":") == 2
    _invite(one)                                        # lifts the id as well
    assert ask("U1") and not _sql(one, "SELECT 1 FROM removed_slack")


def test_a_removed_person_on_slack_under_a_members_address_is_that_member(one, monkeypatch):
    says = {"U1": PAT}
    ask = _slack(monkeypatch, one, {PAT: "U1"}, says)
    _remove(one)
    says["U1"] = ANN
    assert ask("U1")


def test_an_old_removal_without_a_slack_id_learns_it_at_the_first_message(one, monkeypatch):
    says = {"U1": PAT, "U2": NEW}
    ask = _slack(monkeypatch, one, {}, says)
    _remove(one)
    _sql(one, "DROP TABLE removed_slack")               # as an older version left it
    assert ask("U2") and not ask("U1")
    says["U1"] = says["U2"] = "somebody@elsewhere.test"
    assert not ask("U1") and ask("U2")


def test_the_id_neo_knows_itself_counts_when_slack_is_silent(one, monkeypatch):
    from neo.core import connections
    connections.register_identity(PAT, slack_uid="U1")
    ask = _slack(monkeypatch, one, {}, {})
    _remove(one)
    assert not ask("U1") and ask("U2")


def test_removing_a_duplicate_row_leaves_the_slack_id_alone(one, monkeypatch):
    s = one.state.store
    s.upsert_user("pat.two@example.com", "pat", "google")
    s.add_alias("pat.two@example.com", PAT)
    ask = _slack(monkeypatch, one, {"pat.two@example.com": "U1"}, {})
    _remove(one, "pat.two@example.com")
    assert ask("U1")


def test_slack_ids_made_with_a_lost_key_could_be_anybody(one, tmp_path, monkeypatch):
    says = {"U1": PAT, "U2": NEW}
    ask = _slack(monkeypatch, one, {PAT: "U1"}, says)
    _remove(one)
    kept = _key_file(tmp_path).read_text()
    _key_file(tmp_path).unlink()
    says["U1"], says["U2"] = "somebody@elsewhere.test", ANN
    assert not ask("U1") and ask("U2")
    _key_file(tmp_path).write_text(kept)
    assert not ask("U1") and ask("U2")


def test_a_slack_id_written_down_without_a_key_is_sealed_later(one, monkeypatch):
    from neo.core import person_seal
    says = {"U1": PAT}
    ask = _slack(monkeypatch, one, {PAT: "U1"}, says)
    with monkeypatch.context() as m:
        m.setattr(person_seal, "_make", lambda p: (_ for _ in ()).throw(OSError("full")))
        _remove(one)
    assert ":" not in str(_sql(one, "SELECT who, person FROM removed_slack"))
    two = _restart(monkeypatch)
    assert str(_sql(two, "SELECT who, person FROM removed_slack")).count(":") == 2
    says["U1"] = "somebody@elsewhere.test"
    assert not ask("U1")
    _invite(two)
    assert ask("U1")


# --- the list itself ----------------------------------------------------------
def _sql(app, sql, *args):
    c = sqlite3.connect(app.state.store.db_path)
    try:
        out = c.execute(sql, args).fetchall()
        c.commit()
        return out
    finally:
        c.close()


def _key_file(tmp_path):
    return tmp_path / "creds" / "removed_people.key"


def _restart(monkeypatch):
    import neo.web.app as m
    from neo.core import web_sessions as ws
    ws._ended.clear()
    ws._cutoffs.clear()
    return m.create_app()


def test_a_guess_cannot_be_checked_against_the_database(one, tmp_path):
    from neo.core.web_sessions import person_key
    _remove(one)
    kept = str(_sql(one, "SELECT who FROM removed_members") +
               _sql(one, "SELECT who FROM session_cutoffs"))
    assert person_key(PAT) not in kept and kept.count(":") == 2
    assert stat.S_IMODE(os.stat(_key_file(tmp_path)).st_mode) == 0o600


def test_plain_entries_are_carried_over(one, monkeypatch):
    from neo.core.web_sessions import person_key
    old = person_key(PAT)
    now = time.time() + 1
    _sql(one, "DELETE FROM users WHERE email = ?", PAT)
    _sql(one, "CREATE TABLE IF NOT EXISTS removed_members (who TEXT PRIMARY KEY, at INTEGER NOT NULL)")
    _sql(one, "INSERT INTO removed_members (who, at) VALUES (?, 5)", old)
    _sql(one, "INSERT INTO session_cutoffs (who, before) VALUES (?, ?)", old, now)
    assert _sso(one, PAT)[1].status_code == 403         # a plain entry still counts
    two = _restart(monkeypatch)
    assert old not in str(_sql(two, "SELECT who FROM removed_members") +
                          _sql(two, "SELECT who FROM session_cutoffs"))
    assert _sql(two, "SELECT at FROM removed_members") == [(5,)]
    assert _sql(two, "SELECT before FROM session_cutoffs") == [(now,)]
    assert _sso(two, PAT)[1].status_code == 403
    assert _sso(two, NEW)[1].status_code == 302
    _invite_store(two)
    assert _sso(two, PAT)[1].status_code == 302


def _invite_store(app):
    app.state.store.add_invited_user(PAT, readmit=True)


@pytest.mark.parametrize("lost", ["gone", "another", "damaged"])
def test_without_the_right_key_nobody_removed_gets_in(one, tmp_path, monkeypatch, lost):
    _remove(one)
    f = _key_file(tmp_path)
    real = f.read_text()
    if lost == "gone":
        f.unlink()
    else:
        f.write_text("ab" * 32 if lost == "another" else "x")
    two = _restart(monkeypatch)
    assert _sso(two, PAT)[1].status_code == 403
    assert _sso(two, NEW)[1].status_code == 403         # cannot tell, so not without an invite
    assert _sso(two, ANN)[1].status_code == 302         # a member always gets in
    two.state.store.add_invited_user(NEW, readmit=True)
    assert _sso(two, NEW)[1].status_code == 302
    if lost == "damaged":
        assert f.read_text() == "x"                     # never replaced
    two.state.store.remove_user(NEW)                    # a removal still counts
    assert _sso(two, NEW)[1].status_code == 403
    f.write_text(real)                                  # the right one is put back
    assert _sso(two, PAT)[1].status_code == 403


def test_a_key_that_cannot_be_written_does_not_stop_a_removal(one, monkeypatch):
    from neo.core import person_seal
    monkeypatch.setattr(person_seal, "_make", lambda p: (_ for _ in ()).throw(OSError("full")))
    _remove(one)
    assert _sso(one, PAT)[1].status_code == 403


def test_cutoffs_made_with_a_lost_key_end_older_sign_ins_only(one, tmp_path, monkeypatch):
    c = _browser(one)
    assert c.post("/auth/password/login", json={"email": ANN, "password": GOOD}).status_code == 200
    time.sleep(0.01)
    _remove(one)
    f = _key_file(tmp_path)
    real = f.read_text()
    f.unlink()
    from neo.core import web_sessions as ws
    s, now = one.state.store, time.time()
    ws._cutoffs.clear()
    assert ws.ended(s, [("a", ANN, now - 60), ("b", ANN, now + 60)]) == {"a"}
    f.write_text(real)
    assert ws.ended(s, [("a", ANN, now - 60)]) == set()  # and it was not remembered


# --- people removed before there was a list -----------------------------------
def test_people_removed_before_the_list_existed(one, monkeypatch):
    s = one.state.store
    s.add_alias(ALIAS, ANN, source="self-link")
    for e in (PAT, ALIAS, "kept@corp-a.example"):
        s.set_user_settings(e, {"timezone": "UTC"}, now=1)
    _sql(one, "DELETE FROM users WHERE email = ?", PAT)          # as versions before did
    _sql(one, "DROP TABLE removed_members_checked")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "kept@corp-a.example")
    from neo.core import personal_accounts as pa
    pa.create_invite(by=ANN, email=PAT, store=s)     # from before they were removed, for all we know
    s.add_alias("p.at@corp-a.example", PAT, source="self-link")
    two = _restart(monkeypatch)
    assert _sso(two, PAT)[1].status_code == 403
    from neo.core import web_sessions as ws
    assert ws.ended(s, [("a", PAT, 5.0), ("b", "p.at@corp-a.example", 5.0),
                        ("c", ANN, 5.0)]) == {"a", "b"}
    for e in (ANN, ALIAS, NEW, "kept@corp-a.example"):
        assert _sso(two, e)[1].status_code == 302, e
    _invite(two)
    assert _sso(two, PAT)[1].status_code == 302


def test_looking_for_them_happens_once(one, monkeypatch):
    one.state.store.set_user_settings(NEW, {"timezone": "UTC"}, now=1)
    two = _restart(monkeypatch)
    assert _sso(two, NEW)[1].status_code == 302


def test_with_multi_user_off_nobody_is_looked_for(one, monkeypatch):
    s = one.state.store
    s.set_user_settings(NEW, {"timezone": "UTC"}, now=1)
    _sql(one, "DROP TABLE removed_members_checked")
    monkeypatch.setenv("VULCAN_MULTI_USER", "0")
    two = _restart(monkeypatch)
    assert not _sql(two, "SELECT * FROM removed_members_checked")
    assert not _sql(two, "SELECT * FROM removed_members")


def test_people_found_at_start_are_signed_out_in_the_same_step(one, monkeypatch):
    from neo.core import removed_members, web_sessions as ws
    s = one.state.store
    s.set_user_settings(PAT, {"timezone": "UTC"}, now=1)
    _sql(one, "DELETE FROM users WHERE email = ?", PAT)
    _sql(one, "DROP TABLE removed_members_checked")
    real = removed_members.write_cutoffs
    monkeypatch.setattr(removed_members, "write_cutoffs",
                        lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    _restart(monkeypatch)
    assert not s.email_allowed_by_db("nobody@else.example")
    assert ws.ended(s, [("a", PAT, 5.0)]) == set()
    monkeypatch.setattr(removed_members, "write_cutoffs", real)
    _restart(monkeypatch)                               # tried again, both parts
    assert ws.ended(s, [("a", PAT, 5.0)]) == {"a"}
    assert removed_members.refused(s, PAT)


def test_no_second_key_next_to_entries_of_a_lost_one(one, tmp_path, monkeypatch):
    """Else no single key would open the whole list again."""
    _remove(one)
    f = _key_file(tmp_path)
    real = f.read_text()
    f.unlink()
    s = one.state.store
    s.add_invited_user(NEW, readmit=True)
    s.remove_user(NEW)
    s.add_invited_user("third@corp-a.example", readmit=True)
    assert not f.exists()
    f.write_text(real)
    two = _restart(monkeypatch)
    assert all(":" in r[0] for r in _sql(two, "SELECT who FROM removed_members"))
    assert _sso(two, PAT)[1].status_code == _sso(two, NEW)[1].status_code == 403
    assert _sso(two, "fourth@corp-a.example")[1].status_code == 302


def test_a_personal_invite_works_while_the_key_is_lost(one, tmp_path, monkeypatch):
    from neo.core import personal_accounts as pa
    pa.create_invite(by=ANN, email=PAT, store=one.state.store)
    _sql(one, "UPDATE org_invites SET created_at = created_at - 60")
    _remove(one)
    _key_file(tmp_path).unlink()
    pa.create_invite(by=ANN, email=NEW, store=one.state.store)
    _sql(one, "UPDATE org_invites SET created_at = created_at + 60 WHERE email = ?", NEW)
    assert _sso(one, NEW)[1].status_code == 302
    assert _sso(one, PAT)[1].status_code == 403         # that invite is older than the removal
    from neo.core import removed_members
    pa.create_invite(by=ANN, phone="+14155550134", store=one.state.store)
    _sql(one, "UPDATE org_invites SET created_at = created_at + 60 WHERE phone IS NOT NULL")
    assert not removed_members.refused(one.state.store, pa.phone_email("+14155550134"))
    assert removed_members.refused(one.state.store, pa.phone_email("+14155550135"))


def test_an_invite_made_without_the_key_still_counts_when_it_is_back(one, tmp_path, monkeypatch):
    from neo.core import personal_accounts as pa
    _remove(one)
    f = _key_file(tmp_path)
    real = f.read_text()
    f.unlink()
    pa.create_invite(by=ANN, email=PAT, store=one.state.store)
    _sql(one, "UPDATE org_invites SET created_at = created_at + 1")
    f.write_text(real)
    two = _restart(monkeypatch)
    assert _sso(two, PAT)[1].status_code == 302
    time.sleep(1.1)
    two.state.store.remove_user(PAT)                    # and a new removal beats that invite
    assert _sso(two, PAT)[1].status_code == 403


def test_the_search_finds_people_also_while_the_key_is_lost(one, tmp_path, monkeypatch):
    from neo.core import removed_members, web_sessions as ws
    s = one.state.store
    _remove(one)
    s.set_user_settings(NEW, {"timezone": "UTC"}, now=1)
    _sql(one, "DROP TABLE removed_members_checked")
    f = _key_file(tmp_path)
    real = f.read_text()
    f.unlink()
    _restart(monkeypatch)
    f.write_text(real)
    _restart(monkeypatch)
    assert removed_members.refused(s, NEW)
    assert ws.ended(s, [("a", NEW, 5.0)]) == {"a"}


def test_a_removed_persons_guest_links_stop(one):
    """A link into one thread needs no account, so removal has to end it too."""
    from neo.core import guest_links as gl
    s = one.state.store
    from neo.core import org_config
    org_config.set(gl.SETTING, True, by=ANN, db=s)
    org_config._clear_cache()
    n, _ = s.get_or_create_task(
        thread_ts="t1", session_uuid="s", conversation_id="c", local_task_id="1", user_message="Plan",
        now=int(time.time()), task_kind="dm_claude", owner_email=ANN)
    for e in (PAT, "guest@outside.example"):
        s.share_task(n, e, shared_by=ANN)
    old, other = gl.mint(s, n, PAT), gl.mint(s, n, "guest@outside.example")
    assert gl.verify(s, old)["email"] == PAT
    _remove(one)
    for token in (old, gl.mint(s, n, PAT)):       # also one sent after the removal
        with pytest.raises(gl.GuestLinkError) as e:
            gl.verify(s, token)
        assert e.value.code == "revoked"
    assert gl.verify(s, other)["email"] == "guest@outside.example"
    _invite(one)
    with pytest.raises(gl.GuestLinkError):
        gl.verify(s, old)                         # the old link stays dead
    assert gl.verify(s, gl.mint(s, n, PAT))["email"] == PAT


@pytest.mark.parametrize("when", ["before", "after"])
def test_guest_links_a_removed_person_gave_out_stop_too(one, when):
    """Else they send one to a private address first and read on through it."""
    from neo.core import guest_links as gl, org_config
    s, out = one.state.store, "guest@outside.example"
    org_config.set(gl.SETTING, True, by=ANN, db=s)
    org_config._clear_cache()
    n, _ = s.get_or_create_task(
        thread_ts="t1", session_uuid="s", conversation_id="c", local_task_id="1", user_message="Plan",
        now=int(time.time()), task_kind="dm_claude", owner_email=ANN)
    s.share_task(n, out, shared_by=PAT)
    token, anns = gl.mint(s, n, out, issued_by=PAT), gl.mint(s, n, out, issued_by=ANN)
    assert gl.verify(s, token)
    if when == "before":
        _remove(one)
    else:
        _remove(one)
        token = gl.mint(s, n, out, issued_by=PAT)
    with pytest.raises(gl.GuestLinkError):
        gl.verify(s, token)
    assert gl.verify(s, anns)["email"] == out
