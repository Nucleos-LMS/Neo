"""After the update that enforces "Ask me first": who used a shared sign-in
without a yes is listed once, its owner answers in one place, and until then the
answer is no. Also: a fault in the resolver refuses, system jobs go on."""
import json
import time
import uuid
from pathlib import Path

import pytest

from neo.core import connections as conns
from neo.core import past_use
from neo.web.tests.test_grants_borrow import (  # noqa: F401  (fixtures)
    ALEX, GUEST, KIT, ROBIN, _as, _registered, _usable, app, base)

URL = "/api/connections/{}/past-use"
THEN = 1_700_000_000


def _task(base, owner, *tools, at=THEN):
    key = uuid.uuid4().hex
    n, _ = base.get_or_create_task(thread_ts=key, session_uuid=key, conversation_id=None,
                                   local_task_id=None, user_message="x", owner_email=owner, now=at)
    base.append_vulcan_message(task_number=n, author="echo", source="vulcan", body="done",
                               turn_tools=json.dumps(list(tools)), now=at)


def _past(app, who=ALEX):
    return _as(app, who).get("/api/connections/borrow-requests").json()["past"]


def _bell(base, who):
    return [n for n in base.list_open_notifications(who) if n.get("ref") == "past-use"]


def _say(app, yes, person=KIT, who=ALEX, slug="clickup"):
    return _as(app, who).post(URL.format(slug), json={"email": person, "approve": yes})


@pytest.fixture
def used(app, base):
    _task(base, KIT, "ClickUp", "calendar")
    _task(base, KIT, "clickup", at=THEN + 50)
    _task(base, ALEX, "clickup")           # the owner
    _task(base, GUEST, "clickup")          # guests never had it
    _task(base, "gone@example.com", "clickup")
    _task(base, ROBIN, "notion")           # nothing shared is connected there
    past_use.at_startup(base)
    return app


def test_the_owner_sees_who_used_it_and_nobody_else_does(used, base):
    assert _past(used) == [{"slug": "clickup", "label": "ClickUp", "person": KIT,
                            "last_used": THEN + 50}]
    assert _past(used, KIT) == [] and _past(used, ROBIN) == []
    assert _usable() is False              # no, until the owner answers
    assert len(_bell(base, ALEX)) == len(_bell(base, KIT)) == 1
    assert _bell(base, ROBIN) == [] and _bell(base, GUEST) == []


def test_yes(used, base):
    assert _say(used, True).status_code == 200
    assert _usable() is True and _past(used) == [] and _bell(base, ALEX) == []
    r = _as(used, ALEX).post("/api/connections/clickup/take-back", json={"email": KIT})
    assert r.status_code == 200 and _usable() is False
    assert _past(used) == []               # answered once, not asked again


def test_no(used, base):
    assert _say(used, False).status_code == 200
    assert _usable() is False and _past(used) == [] and _bell(base, ALEX) == []
    assert _say(used, True).status_code == 404
    # they can still ask, like anyone
    r = _as(used, KIT).post("/api/connections/clickup/request-borrow", json={})
    assert r.status_code == 201


def test_only_the_owner_answers_and_only_about_the_list(used):
    assert _say(used, True, who=KIT).status_code == 403
    assert _say(used, True, who=ROBIN).status_code == 403
    assert _say(used, True, person=GUEST).status_code == 404
    assert _say(used, True, person=ROBIN).status_code == 404
    assert _as(used, ALEX).post(URL.format("clickup"), json={"email": KIT}).status_code == 400
    assert _usable() is False


def test_a_task_cannot_answer(used):
    from neo.web.turn_auth import HUMAN_TAP_ROUTES
    assert any(m == "POST" and p.search(URL.format("clickup")) for m, p in HUMAN_TAP_ROUTES)


def test_it_is_taken_once(used, base):
    _task(base, ROBIN, "clickup", at=int(time.time()))
    assert past_use.take_stock() is None
    assert [p["person"] for p in _past(used)] == [KIT]


def test_a_new_server_has_nothing_to_answer(app, base):
    past_use.at_startup(base)
    assert _past(app) == [] and _bell(base, ALEX) == []


def test_shared_with_everyone_asks_nobody(app, base):
    base.set_connection_sharing("clickup", "org", set_by=ALEX)
    _task(base, KIT, "clickup")
    past_use.at_startup(base)
    assert _past(app) == [] and _usable() is True


def test_an_app_registered_since_under_the_name_gets_no_old_yes(used, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "same_registration", lambda slug, mark, when: False)
    assert _past(used) == [] and _say(used, True).status_code == 404


def test_a_fault_leaves_it_for_the_next_start(app, base, monkeypatch):
    _task(base, KIT, "clickup")
    with monkeypatch.context() as m:
        m.setattr(past_use, "_evidence", lambda *a: 1 / 0)
        past_use.at_startup(base)
    past_use.at_startup(base)
    assert [p["person"] for p in _past(app)] == [KIT]


# --- the resolver itself ------------------------------------------------------

def test_a_resolver_fault_refuses_a_person_and_not_a_system_job(app, monkeypatch):
    shared = app.state.t_creds / "clickup_token.json"

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(conns, "credentials_for", boom)
    for who in (KIT, GUEST, "nobody@example.com"):
        with pytest.raises(conns.CredentialDenied):
            conns.resolve_token_file("clickup", user=who, default=shared)
    # a turn whose requester could not be read is not a system job
    monkeypatch.setenv("NEO_TURN_TOKEN", "invented")
    with pytest.raises(conns.CredentialDenied):
        conns.resolve_token_file("clickup", default=shared)
    monkeypatch.delenv("NEO_TURN_TOKEN")
    monkeypatch.setattr(conns, "current_principal", lambda: None)
    assert conns.resolve_token_file("clickup", default=shared) == shared
    assert conns.resolve_token_file("clickup", user=ALEX, default=shared) == shared


def test_a_member_waits_for_the_yes_and_a_timer_does_not(app, monkeypatch):
    shared = Path(app.state.t_creds / "clickup_token.json")
    with pytest.raises(conns.CredentialDenied):
        conns.resolve_token_file("clickup", user=KIT, default=shared)
    monkeypatch.setattr(conns, "current_principal", lambda: None)
    assert conns.resolve_token_file("clickup", default=shared) == shared


def test_the_directory_administrators_sign_in_asks_who_it_is_for(app, monkeypatch):
    from neo.domain.app_plugins.google_admin import client as ga
    creds = Path(app.state.t_creds)
    (creds / ga.TOKEN_FILENAME).write_text(json.dumps({"access_token": "invented"}))
    (creds / ga.FLAG_FILENAME).write_text("")
    monkeypatch.setattr(ga, "_creds_dir", lambda: creds)
    monkeypatch.setattr(conns, "current_principal", lambda: KIT)
    with pytest.raises(conns.CredentialDenied):
        ga.GoogleAdminConfig.load()
    monkeypatch.setattr(conns, "current_principal", lambda: None)
    with pytest.raises(conns.CredentialDenied, match="saying who"):
        ga.GoogleAdminConfig.load()
    cfg = ga.GoogleAdminConfig.load(conns.AUTOMATION_PRINCIPAL())     # the daily check
    assert cfg.access_token == "invented" and cfg.path == creds / ga.TOKEN_FILENAME
