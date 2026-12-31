"""Delete my account, tried by somebody who wanted to break it.

Most of these failed on the first version of the feature; the rest hold it to
what it already did.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from neo.core import deleted_accounts as da
from neo.core import passwords as pw
from neo.web import account_deletion as ad
from neo.web import task_lifecycle as tl
from neo.web.tests.test_delete_my_account import (  # noqa: F401 - app is a fixture
    BOSS, GO, GOOD, GUS, KIM, PAT, _browser, _db, _delete, _signin, _task, app)


# --- guessing the password --------------------------------------------------

def test_guesses_sent_at_the_same_moment_do_not_get_past_the_limit(app, monkeypatch):
    c = _signin(app)
    cookie, tried, lock = c.cookies["vulcan_session"], [], threading.Lock()
    real = pw.verify

    def slow(email, password, **kw):
        with lock:
            tried.append(password)
        time.sleep(0.3)
        return real(email, password, **kw)
    monkeypatch.setattr(pw, "verify", slow)
    import httpx
    import asyncio

    async def burst():
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="https://testserver",
                                     cookies={"vulcan_session": cookie}) as h:
            return await asyncio.gather(*(
                h.post("/api/me/account/delete", json={"confirm": "DELETE", "password": f"x{i}"})
                for i in range(20)))
    codes = [r.status_code for r in asyncio.run(burst())]
    assert len(tried) <= pw.EMAIL_LIMITER.limit, codes
    assert 429 in codes and app.state.store.get_user(PAT)


def test_the_right_password_is_not_counted_as_a_miss(app):
    c = _signin(app, BOSS)          # refused for another reason, again and again
    for _ in range(pw.EMAIL_LIMITER.limit + 2):
        assert c.post("/api/me/account/delete", json=GO).status_code == 409


# --- invited back while it is still being cleaned up ------------------------



def test_an_invitation_waits_for_the_clean_up_and_is_never_eaten_by_it(app, tmp_path, monkeypatch):
    s = app.state.store
    boss = _signin(app, BOSS)
    with monkeypatch.context() as m:
        did = ad.begin(s, PAT)
        m.setattr(ad, "_step_apps", lambda *a: 1 / 0)
        assert ad.run(s, did, grace=0) is False
    r = boss.post("/api/org/members", json={"email": PAT})
    assert (r.status_code, r.json()["error"]) == (409, "account_being_deleted")
    assert s.get_user(PAT) is None
    # Sharing a thread with them does not bring half an account back either.
    n = _task(app, 1, KIM)
    s.share_task(n, PAT, shared_by=KIM, invite=True)
    assert s.get_user(PAT) is None
    assert ad.run(s, did, grace=0)
    assert boss.post("/api/org/members", json={"email": PAT}).status_code == 200
    pw.set_password(PAT, GOOD, db=s)
    assert _signin(app, PAT).get("/api/me").status_code == 200


def test_an_invitation_in_the_middle_of_the_second_pass(app):
    s = app.state.store
    _delete(app)
    did = da.open_deletions(s)[0]["id"]
    seen = []
    real = ad._step_logins

    def meanwhile(people):
        try:
            s.add_invited_user(PAT)
            seen.append("in")
        except da.AccountDeleted:
            seen.append("wait")
        return real(people)
    ad._step_logins = meanwhile
    try:
        assert ad.run(s, did, grace=0)
    finally:
        ad._step_logins = real
    assert seen == ["wait"], "a new account inside a pass that deletes the old one"
    assert s.add_invited_user(PAT) and not da.refused(s, PAT)


def test_a_restart_in_the_second_pass_does_not_wait_another_13_hours(app, monkeypatch):
    s = app.state.store
    _delete(app)
    did = da.open_deletions(s)[0]["id"]
    with s._conn() as c:
        c.execute("UPDATE account_deletions SET swept_at = 1")

    class Killed(BaseException):
        pass

    def die(*a, **k):
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(ad, "_step_logins", die)
        with pytest.raises(Killed):
            ad.resume(s)
    assert ad.resume(s) == 1 and da.get(s, did)["state"] == "done"


# --- files ------------------------------------------------------------------

@pytest.fixture
def spaces(app, tmp_path, monkeypatch):
    base = tmp_path / "spaces"
    base.mkdir()
    monkeypatch.setattr(tl, "workspace_for",
                        lambda store, task: base / f"task-{task['task_number']}")
    monkeypatch.setattr(tl, "_workspace_is_purgeable",
                        lambda ws: Path(ws).parent == base and not Path(ws).is_symlink())
    return base


def test_files_that_will_not_go_are_tried_again(app, spaces, monkeypatch):
    s = app.state.store
    bad, good = _task(app, 1, PAT), _task(app, 2, PAT)
    for n in (bad, good):
        (spaces / f"task-{n}").mkdir()
        (spaces / f"task-{n}" / "diary.txt").write_text("private")
    real = tl.shutil.rmtree

    def busy(p, *a, **k):
        if Path(p).name == f"task-{bad}":
            raise OSError("busy")
        return real(p, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(tl.shutil, "rmtree", busy)
        _delete(app)
    did = da.open_deletions(s)[0]["id"]
    assert (spaces / f"task-{bad}" / "diary.txt").exists()
    assert da.get(s, did)["state"] == "deleting", "it said it was done with files left"
    assert not (spaces / f"task-{good}").exists(), "one bad folder must not hold up the rest"
    assert s.get_task(bad) is None, "nor keep the messages"
    assert ad.resume(s) == 1
    assert not (spaces / f"task-{bad}").exists()
    d = da.get(s, did)
    assert d["state"] == "settling" and d["counts"]["threads"] == 2


def test_work_that_could_not_be_stopped_is_tried_again(app, spaces, monkeypatch):
    s = app.state.store
    n = _task(app, 1, PAT)
    with monkeypatch.context() as m:
        m.setattr(tl, "task_processes", lambda *a, **k: None)
        _delete(app)
    did = da.open_deletions(s)[0]["id"]
    assert da.get(s, did)["state"] == "deleting" and s.get_task(n)
    assert ad.resume(s) == 1 and s.get_task(n) is None


# --- other people's names ---------------------------------------------------

def _say(app, n, author, source, body="hello"):
    with app.state.store._conn() as c:
        c.execute("INSERT INTO vulcan_thread_messages (task_number, author, source, kind,"
                  " body, created_at) VALUES (?, ?, ?, 'text', ?, 1)", (n, author, source, body))


def _authors(app, n):
    with _db(app) as c:
        return [r[0] for r in c.execute(
            "SELECT author FROM vulcan_thread_messages WHERE task_number = ? AND body = 'hello'"
            " ORDER BY id", (n,))]


@pytest.mark.parametrize("name", ["echo", "Echo", "reminder", "task:9"])
def test_a_person_called_like_neo_does_not_rename_neo(app, name):
    s = app.state.store
    n = _task(app, 1, KIM)
    for a in ("echo", "reminder", "task:9"):
        for src in ("web", "slack"):
            _say(app, n, a, src)
    s.upsert_user(PAT, name, "google")      # the name comes from their own profile
    _delete(app)
    assert _authors(app, n) == ["echo", "echo", "reminder", "reminder", "task:9", "task:9"]


def test_a_learned_nickname_does_not_rename_other_people(app):
    s = app.state.store
    s.add_alias("alex", PAT, source="slack-profile-learned")
    n = _task(app, 1, KIM)
    _say(app, n, "alex", "teams")           # a customer, also called Alex
    s.upsert_user(PAT, "Pat Example", "google")
    _say(app, n, "Pat Example", "slack")
    _delete(app)
    assert _authors(app, n) == ["alex", "Former member"]
    with _db(app) as c:
        assert not c.execute("SELECT 1 FROM user_aliases WHERE alias = 'alex'").fetchone()


# --- apps -------------------------------------------------------------------

def test_a_running_app_loses_the_permissions_the_leaver_gave_it(app, monkeypatch):
    from neo.domain import app_service, org_apps
    s = app.state.store
    org_apps.add_app({"slug": "svc", "display_name": "svc", "kind": "app",
                      "identity_mode": "personal"}, created_by=PAT)
    org_apps.add_owner("svc", KIM, actor=PAT)
    with s._conn() as c:
        c.execute("UPDATE org_apps SET spec_json = json_set(spec_json, '$.kind', 'service',"
                  " '$.permissions', json('[\"host_loopback\"]'))")
        c.execute("INSERT INTO org_app_permissions (slug, permission, granted_by, granted_at)"
                  " VALUES ('svc', 'host_loopback', ?, 1)", (PAT,))
    org_apps._bump_registry_cache()
    calls = []
    monkeypatch.setattr(app_service, "restart", lambda slug, *a, **k: calls.append(
        (slug, org_apps.has_permission(slug, "host_loopback"))) or {})
    _delete(app)
    assert org_apps._owner_of("svc") == KIM
    assert calls and set(calls) == {("svc", False)}, "it kept running with the old permission"


# --- what was handed out before ---------------------------------------------

def test_tokens_handed_out_before_are_dead_after(app):
    from starlette.testclient import TestClient
    from neo.core import password_reset, turn_principal as tp
    s = app.state.store
    n = _task(app, 1, PAT)
    turn, reset = tp.mint(n, PAT), password_reset.mint(PAT, db=s)
    c = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 5000))
    assert c.get("/api/me", headers={"X-Neo-Turn-Token": turn}).status_code == 200
    assert password_reset.lookup(reset, db=s) == PAT
    _delete(app)
    assert c.get("/api/me", headers={"X-Neo-Turn-Token": turn}).status_code == 401
    assert not password_reset.lookup(reset, db=s)


# --- things later releases store about a person ------------------------------

def _hold(app, n, who, text):
    with app.state.store._conn() as c:
        sid = f"s-{n}-{who}"
        c.execute("INSERT INTO held_sends (id, task_number, requester, path, digest, seal, same,"
                  " frozen, created_at, expires_at) VALUES (?, ?, ?, 'mail', 'd', 's', ?, ?, 1,"
                  " 9999999999)", (sid, n, who, sid, text))
        c.execute("INSERT INTO held_send_files (send_id, idx, name, data) VALUES (?, 0, 'a.pdf', ?)",
                  (sid, text.encode()))


def test_messages_waiting_for_the_leavers_yes_go_and_others_stay(app):
    s = app.state.store
    mine, kims = _task(app, 1, PAT), _task(app, 2, KIM)
    s.share_task(kims, PAT, shared_by=KIM)
    _hold(app, mine, PAT, "pat to a customer")
    _hold(app, kims, PAT, "pat in kim's thread")
    _hold(app, kims, KIM, "kim to a customer")
    _delete(app)
    with _db(app) as c:
        assert [tuple(r) for r in c.execute("SELECT requester, frozen FROM held_sends")] == [
            (KIM, "kim to a customer")]
        assert [bytes(r[0]) for r in c.execute("SELECT data FROM held_send_files")] == [
            b"kim to a customer"]


def test_a_standing_yes_to_an_app_goes_with_the_person_who_gave_it(app):
    from neo.domain import org_apps
    org_apps.add_app({"slug": "kims", "display_name": "kims", "kind": "app",
                      "identity_mode": "personal"}, created_by=KIM)
    org_apps.share_app("kims", PAT, actor=KIM)
    with app.state.store._conn() as c:
        for who in (PAT, KIM):
            c.execute("INSERT INTO app_standing_runs (slug, requester, code, params, approved_at)"
                      " VALUES ('kims', ?, 'c', ?, 1)", (who, f"to={who}"))
    _delete(app)
    with _db(app) as c:
        assert [tuple(r) for r in c.execute("SELECT requester, params FROM app_standing_runs")] == [
            (KIM, f"to={KIM}")]


def test_a_colleague_who_gets_a_service_app_also_keeps_its_data(app):
    from neo.domain import app_leftovers, org_apps
    for slug, who in (("theirs", PAT), ("kims", KIM)):
        org_apps.add_app({"slug": slug, "display_name": slug, "kind": "app",
                          "identity_mode": "personal"}, created_by=who)
        c = org_apps._conn()
        try:
            me, owner, _claim, _mine = app_leftovers._look(c, slug)
            app_leftovers._claim(c, slug, me, owner)
            c.commit()
        finally:
            c.close()
    org_apps.add_owner("theirs", KIM, actor=PAT)
    _delete(app)
    assert org_apps._owner_of("theirs") == KIM
    c = org_apps._conn()
    try:
        for slug in ("theirs", "kims"):
            _me, _owner, claim, mine = app_leftovers._look(c, slug)
            assert mine, f"{slug} would be refused its own data"
            assert PAT not in claim["registration"] and claim["owner"] != PAT
    finally:
        c.close()


def test_signing_in_after_deleting_is_refused_in_words_whichever_way_it_comes(app, monkeypatch):
    """A way in that does not know about deleted accounts still gets no crash."""
    from starlette.testclient import TestClient

    @app.get("/zz-another-way-in")
    def another_way_in():
        app.state.store.upsert_user(PAT, None, "google")
    # the app's own catch-all pages come first otherwise
    app.router.routes.insert(0, app.router.routes.pop())
    _delete(app)
    c = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    r = c.get("/zz-another-way-in")
    assert (r.status_code, r.json()["error"]) == (403, "account_deleted")
    r = c.get("/zz-another-way-in", headers={"accept": "text/html"})
    assert r.status_code == 403 and "No access yet" in r.text
    assert app.state.store.get_user(PAT) is None
