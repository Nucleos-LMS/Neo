"""The main owner hands this Neo over: only the main owner, only with proof,
and nobody ends up with somebody else's sign-in."""
from __future__ import annotations

import json
import time

import pytest

from neo.core import connections, integrations_registry as reg, org_config, vault
from neo.web import account_deletion as ad
from neo.web import owner_handover as oh
from neo.web.tests.test_delete_my_account import (  # noqa: F401 - app is a fixture
    BOSS, GOOD, GUS, KIM, PAT, _db, _delete, _signin, _sso, _task, app,
)

URL = "/api/me/account/hand-over"
GO = {"to": KIM, "confirm": "HAND OVER", "password": GOOD}


@pytest.fixture
def neo(app, monkeypatch):  # noqa: F811
    for k in (*oh._PINS, "NEO_PRIMARY_USER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(oh, "start_finish", lambda store: None)
    s = app.state.store
    org_config.set("primary_user_email", BOSS, db=s)
    s.set_user_role(KIM, "super_admin")
    with s._conn() as c:
        c.execute("UPDATE users SET is_primary = (email = ?), last_seen_at = 1", (BOSS,))
    org_config._clear_cache()
    return app


def _own_row():
    return next(i for i in reg.all_integrations()
                if i.token_file in oh._own_files() and i.flag_file)


def _shared_row():
    return next(i for i in reg.all_integrations()
                if i.token_file and not i.per_user_only and not reg.is_persons_own(i)
                and i.token_file not in oh._own_files())


def _put(path, who):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"email": who, "access_token": "x"}))


def _who(path):
    return json.loads(path.read_text())["email"] if path.exists() else None


def _marker(app):  # noqa: F811
    with _db(app) as c:
        return oh._kv(c, oh.MARKER)


def test_only_the_main_owner_with_the_word_and_the_password(neo):
    c = _signin(neo, BOSS)
    for body, status, code in (
        ({**GO, "confirm": "hand over"}, 400, "confirm_wrong"),
        ({**GO, "password": "nope"}, 403, "password_wrong"),
        ({**GO, "to": ""}, 400, "cannot_take"),
        ({**GO, "to": [KIM]}, 400, "cannot_take"),
        ({**GO, "to": PAT}, 409, "cannot_hand_over"),
        ({**GO, "to": BOSS}, 409, "cannot_hand_over"),
        ({**GO, "to": "nobody@example.net"}, 409, "cannot_hand_over"),
    ):
        r = c.post(URL, json=body)
        assert (r.status_code, r.json()["error"]) == (status, code), body
    assert c.post(URL, data=GO).status_code == 415
    for other in (KIM, PAT, GUS):       # a super admin cannot take it either
        r = _signin(neo, other).post(URL, json={**GO, "to": other})
        assert (r.status_code, r.json()["error"]) == (409, "cannot_hand_over"), other
        r = _signin(neo, other).post(URL, json=GO)
        assert r.json().get("reason") in ("not_main_owner",), other
    assert org_config.primary_user_email(db=neo.state.store) == BOSS and not _marker(neo)


def test_an_old_sign_in_is_not_proof_and_neo_itself_may_never(neo):
    from neo.core import passwords
    from neo.web.turn_auth import HUMAN_TAP_ROUTES, INJECTED_MARK
    passwords.clear_password(BOSS, db=neo.state.store)
    body = {"to": KIM, "confirm": "HAND OVER"}
    assert _sso(neo, BOSS, ago=3600).post(URL, json=body).json()["error"] == "sign_in_again"
    assert _sso(neo, BOSS, **{INJECTED_MARK: True}).post(URL, json=body).status_code in (401, 403)
    assert any(m in ("*", "POST") and rx.match(URL) for m, rx in HUMAN_TAP_ROUTES)
    assert _sso(neo, BOSS).post(URL, json=body).status_code == 200


def test_it_offers_only_super_admins_who_have_signed_in(neo):
    s = neo.state.store
    c = _signin(neo, BOSS)
    d = c.get("/api/me/account/deletion").json()
    assert d["blocked"] == "main_owner"
    assert [p["email"] for p in d["hand_over"]["people"]] == [KIM]
    with s._conn() as x:
        x.execute("UPDATE users SET last_seen_at = NULL WHERE email = ?", (KIM,))
    assert c.get("/api/me/account/deletion").json()["hand_over"] == {
        "possible": False, "why": "nobody", "people": [], "confirm_word": "HAND OVER"}
    assert "hand_over" not in _signin(neo, PAT).get("/api/me/account/deletion").json()


@pytest.mark.parametrize("name", ["NEO_PRIMARY_USER", "NEO_DM_CHANNEL"])
def test_not_when_the_servers_settings_file_names_the_owner(neo, monkeypatch, name):
    monkeypatch.setenv(name, BOSS)
    c = _signin(neo, BOSS)
    assert c.get("/api/me/account/deletion").json()["hand_over"]["why"] == "server_fixed"
    assert c.post(URL, json=GO).json()["reason"] == "server_fixed"


def test_everyone_keeps_their_own_sign_ins_and_the_old_owner_can_then_leave(neo):
    s, base = neo.state.store, reg.creds_dir()
    mine, ours = _own_row(), _shared_row()
    _put(base / mine.token_file, BOSS)
    (base / mine.flag_file).write_text("")
    _put(base / ours.token_file, "org")
    kims = connections.user_creds_dir(KIM)
    _put(kims / mine.token_file, KIM)
    note = vault.add_entry("Bank", vault.KIND_LOGIN, password="p", owner="")
    old = _task(neo, 1, None)
    with s._conn() as c:
        c.execute("UPDATE tasks SET owner_email = NULL, status = 'done'")
    assert _signin(neo, BOSS).post(URL, json=GO).status_code == 200

    # The name changed; the next owner's sign-ins wait until nobody remembers.
    assert org_config.primary_user_email(db=s) == KIM
    bosss = connections.user_creds_dir(BOSS)
    assert _who(bosss / mine.token_file) == BOSS and (bosss / mine.flag_file).exists()
    assert not (base / mine.token_file).exists() and _who(kims / mine.token_file) == KIM
    assert _who(base / ours.token_file) == "org"
    assert s.get_task(old)["owner_email"] == BOSS
    entry = next(e for e in vault._load_store() if e["id"] == note["id"])
    assert entry["owner"] == BOSS
    r = _signin(neo, BOSS).post("/api/me/account/delete", json={"confirm": "DELETE", "password": GOOD})
    assert r.json()["reason"] == "handing_over"

    assert oh.finish(s) and not oh.finish(s) and not _marker(neo)
    assert _who(base / mine.token_file) == KIM
    with _db(neo) as c:
        assert [r[0] for r in c.execute("SELECT email FROM users WHERE is_primary = 1")] == [KIM]
    assert _signin(neo, KIM).get("/api/me/account/deletion").json()["blocked"] == "main_owner"
    _delete(neo, BOSS)
    assert not s.get_user(BOSS) and not (bosss / mine.token_file).exists()
    assert _who(base / mine.token_file) == KIM and _who(base / ours.token_file) == "org"


def test_a_sign_in_written_late_never_reaches_the_wrong_person(neo):
    s, base, i = neo.state.store, reg.creds_dir(), _own_row()
    for who, stays in ((BOSS, False), (KIM, True), ("", False)):
        org_config.set("primary_user_email", BOSS, db=s)
        oh.hand_over(s, BOSS, KIM)
        _put(base / i.token_file, who)
        oh.finish(s)
        assert (_who(base / i.token_file) == KIM) is stays, who
        (base / i.token_file).unlink(missing_ok=True)
    assert _who(connections.user_creds_dir(BOSS) / i.token_file) == BOSS


def test_a_failure_puts_everything_back(neo, monkeypatch):
    s, base, i = neo.state.store, reg.creds_dir(), _own_row()
    _put(base / i.token_file, BOSS)

    def boom(*a):
        raise RuntimeError("disk")
    monkeypatch.setattr(oh, "_switch", boom)
    with pytest.raises(RuntimeError):
        oh.hand_over(s, BOSS, KIM)
    assert _who(base / i.token_file) == BOSS and not _marker(neo)
    assert org_config.primary_user_email(db=s) == BOSS


@pytest.mark.parametrize("switched", [False, True])
def test_a_restart_in_the_middle_is_settled_by_the_sweep(neo, monkeypatch, switched):
    s, base, i = neo.state.store, reg.creds_dir(), _own_row()
    _put(base / i.token_file, BOSS)
    _put(connections.user_creds_dir(KIM) / i.token_file, KIM)
    if switched:
        oh.hand_over(s, BOSS, KIM)
    else:
        monkeypatch.setattr(oh, "_commit", lambda *a: None)   # killed right before it
        oh.hand_over(s, BOSS, KIM)
    assert not oh.resume(s)                                    # too soon
    with s._conn() as c:
        c.execute("UPDATE org_kv SET updated_at = ? WHERE key = ?", (int(time.time()) - 60, oh.MARKER))
    assert oh.resume(s) and not _marker(neo)
    now = KIM if switched else BOSS
    assert org_config.primary_user_email(db=s) == now and _who(base / i.token_file) == now


def test_not_while_neo_is_working_for_them(neo):
    s = neo.state.store
    _task(neo, 1, BOSS)
    with s._conn() as c:
        c.execute("UPDATE tasks SET status = 'running'")
    assert _signin(neo, BOSS).post(URL, json=GO).json()["reason"] == "still_running"


def test_alerts_and_calls_stop_going_to_the_old_owner(neo, monkeypatch):
    s = neo.state.store
    monkeypatch.setattr(oh, "_slack_ids", lambda e: ["U0KIM0001"] if e == KIM else ["U0BOSS001"])
    org_config.set("slack_owner_user_ids", "U0BOSS001,U0PAT0001", db=s)
    org_config.set("owner_phone_number", "+15555550100", db=s)
    oh.hand_over(s, BOSS, KIM)
    assert not org_config.get("owner_phone_number", db=s)
    got = org_config.get("slack_owner_user_ids", db=s)
    got = got.split(",") if isinstance(got, str) else list(got)
    assert got == ["U0KIM0001", "U0PAT0001"]


def test_a_stale_memory_does_not_let_the_new_main_owner_delete_themselves(neo, monkeypatch):
    s = neo.state.store
    oh.hand_over(s, BOSS, KIM)
    oh.finish(s)
    monkeypatch.setattr(ad, "_primary", lambda store: BOSS)
    with pytest.raises(ad.Blocked, match="main_owner"):
        ad.begin(s, KIM)
