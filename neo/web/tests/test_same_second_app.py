"""A yes, a card or a grant for a deleted app says nothing about an app of the
same name registered within the same second. Records from before registrations
had a number are told apart by the clock, as they always were."""
import json
import sqlite3
import time

import pytest

from neo.core import connections as conns
from neo.core import past_use
from neo.web.tests.test_app_deleted_meanwhile import CO, MEMBER, _spec, people  # noqa: F401
from neo.web.tests.test_grants_borrow import (  # noqa: F401 - app and base are fixtures
    KIT, OWN, ROBIN, _registered, app, base)

NOW, SLUG = 1_800_000_000, "acme_expense"
CARD = {"type": "share", "resource": "app", "id": SLUG, "grantee": CO, "draft_id": "share-acme"}


@pytest.fixture
def frozen(people, monkeypatch):  # noqa: F811
    from neo.domain import access_requests as ar
    monkeypatch.setattr(people.time, "time", lambda: NOW)
    monkeypatch.setattr(ar, "is_org_member", lambda e: True)
    people.add_app(_spec(), created_by=MEMBER)
    return people


@pytest.fixture
def thread(frozen, monkeypatch, tmp_path):
    from neo.core.storage import Store
    from neo.web.routes import tasks
    monkeypatch.setattr(tasks, "mirror_to_channels", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(tasks, "_hold_group_posts", lambda *a, **k: set(), raising=False)
    store = Store(tmp_path / "state.db")
    n, _ = store.get_or_create_task(thread_ts="t-1", owner_email=MEMBER, now=NOW, session_uuid="s-1",
                                    conversation_id="c-1", local_task_id="l-1", user_message="hi")
    task = dict(store.get_task(n))

    def show(**more):
        assert tasks._deliver_neo_reply(store, dict(task), f"Here.\n\n[DRAFT_CARD: {json.dumps({**CARD, **more})}]\n")
        return store.get_vulcan_draft(n, "share-acme")
    show.store, show.n = store, n
    return show


def _again(oa, slug=SLUG, spec=None, by=MEMBER):
    before = oa.record_stamp(slug)
    oa.remove_app(slug, actor=by)
    oa.add_app(spec or _spec(), created_by=by)
    assert before[:2] == oa.record_stamp(slug)[:2] and before != oa.record_stamp(slug)



def _run(row, who=MEMBER):
    """The last step every way to approve a share card ends in."""
    from neo.domain import share_cards
    return share_cards.execute(json.loads(row["draft_meta_json"]), who, asked_at=row["created_at"])


def _unnumbered(oa):
    db = sqlite3.connect(oa._db_path())
    with db:
        db.execute("UPDATE org_apps SET reg_id = NULL")
    db.close()


# --- share cards --------------------------------------------------------------

def test_an_old_share_card_does_not_share_the_new_app(frozen, thread):
    from neo.domain.share_cards import ShareCardError
    row = thread()
    _again(frozen)
    with pytest.raises(ShareCardError, match="earlier app"):
        _run(row)
    assert frozen.list_shares(SLUG) == []


def test_a_share_card_for_the_app_there_is_still_works(frozen, thread):
    row = thread()
    frozen.add_app({**_spec(), "display_name": "Another name"}, created_by=MEMBER)
    assert _run(row)["ok"] and frozen.list_shares(SLUG) == [CO]


@pytest.mark.parametrize("used", [None, "sent", "dismissed"])
def test_shown_again_it_is_a_new_question(frozen, thread, used):
    first = thread()
    if used:
        thread.store.update_vulcan_draft(thread.n, "share-acme", draft_meta_json=json.dumps(
            {**json.loads(first["draft_meta_json"]), used: True}))
    _again(frozen)
    second = thread()
    assert second["id"] != first["id"] and not json.loads(second["draft_meta_json"]).get(used or "sent")
    assert _run(second)["ok"] and frozen.list_shares(SLUG) == [CO]
    assert thread()["id"] == second["id"]       # the same question stays one card


def test_a_page_that_showed_the_old_card_does_not_approve_the_new_one(frozen, thread):
    from neo.web import card_seen
    first = thread()
    _again(frozen)
    assert card_seen._mark(first) != card_seen._mark(thread())


def test_a_turn_cannot_say_which_app_a_card_is_for(frozen, thread):
    from neo.domain.share_cards import ShareCardError
    _again(frozen)
    mark = frozen._stamp_mark(SLUG)
    frozen.remove_app(SLUG, actor=MEMBER)
    row = thread(app_mark=mark)
    assert json.loads(row["draft_meta_json"]).get("app_mark") != mark
    frozen.add_app(_spec(), created_by=MEMBER)
    with pytest.raises(ShareCardError):
        _run(row)


def test_a_card_from_before_marks(frozen, thread):
    """For an app from before the update it works as it did. An app with a number
    was registered after the update, so after the card."""
    from neo.domain.share_cards import ShareCardError
    row = thread()
    row["draft_meta_json"] = json.dumps(CARD)
    with pytest.raises(ShareCardError, match="new card"):
        _run(row)
    _unnumbered(frozen)
    with pytest.raises(ShareCardError):
        _run({**row, "created_at": NOW - 1})
    assert _run(row)["ok"]


def test_a_slack_copy_for_the_new_app_is_a_new_question(frozen, thread):
    from neo.core import card_state, claude_tools
    first = thread()
    thread.store.update_vulcan_draft(thread.n, "share-acme", draft_meta_json=json.dumps(
        {**json.loads(first["draft_meta_json"]), "sent": True}))

    def written():
        return claude_tools.parse_draft_cards(f"[DRAFT_CARD: {json.dumps(CARD)}]")[1][0]
    assert card_state.again(thread.store, thread.n, written()) is None
    _again(frozen)
    card, _whose = card_state.again(thread.store, thread.n, written())
    assert not card.get("sent") and _run({"draft_meta_json": json.dumps(card), "created_at": NOW})["ok"]


# --- a yes to an access request, replaced while it is carried out -------------

@pytest.mark.parametrize("what", ["app", "app_owner"])
def test_replaced_between_the_check_and_the_share(frozen, monkeypatch, what):
    from neo.domain import access_requests as ar
    from neo.web.tests.test_app_asked_for import _file
    row = _file(resource=what)
    real = ar._open_note

    def slow(*a, **k):
        _again(frozen)
        return real(*a, **k)
    monkeypatch.setattr(ar, "_open_note", slow)
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")
    assert frozen.list_shares(SLUG) == [] and CO not in frozen.list_owners(SLUG)


def test_a_request_from_before_marks_is_not_for_a_numbered_app(frozen):
    from neo.domain import access_requests as ar
    from neo.web.tests.test_app_asked_for import _file
    row = _file()
    db = sqlite3.connect(frozen._db_path())
    with db:
        db.execute("UPDATE access_requests SET app_marks = NULL")
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")
    assert e.value.code == "app_replaced"
    _unnumbered(frozen)
    assert ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")["status"] == "approved"


# --- the use of a shared sign-in ----------------------------------------------

@pytest.fixture
def shared(app, monkeypatch):  # noqa: F811
    from neo.domain import org_apps
    monkeypatch.setattr(time, "time", lambda: NOW)
    _registered(app)
    return org_apps


def _renew(oa):
    before = oa.record_stamp(OWN)
    spec = {k: v for k, v in oa.get_spec(OWN).items() if not k.startswith("_")}
    oa.remove_app(OWN, actor=ROBIN)
    oa.add_app(spec, created_by=ROBIN, visibility="org")
    conns.org_credential_file(OWN).write_text(json.dumps({"api_key": "invented"}))
    assert before[:2] == oa.record_stamp(OWN)[:2] and before != oa.record_stamp(OWN)


def _yes(base, mark):
    base.grant_connection(ROBIN, KIT, OWN, granted_by=ROBIN, app_mark=mark)
    return conns.shared_use_approved(KIT, OWN)


def test_a_grant_is_for_one_registration(shared, base):  # noqa: F811
    old = shared._stamp_mark(OWN)
    assert _yes(base, old) is True
    _renew(shared)
    assert _yes(base, old) is False         # written late, by a yes to the old app
    assert _yes(base, shared._stamp_mark(OWN)) is True


def test_a_grant_from_before_marks(shared, base):  # noqa: F811
    assert _yes(base, None) is False
    _unnumbered(shared)
    assert _yes(base, None) is True
    with base._conn() as c:
        c.execute("UPDATE connection_grants SET updated_at = ?", (NOW - 1,))
    assert conns.shared_use_approved(KIT, OWN) is False


def test_an_older_database_gets_the_column_and_keeps_its_grants(tmp_path):
    from neo.core import storage
    from neo.core.storage import Store
    db = tmp_path / "old.db"
    Store(db).grant_connection(ROBIN, KIT, OWN)
    c = sqlite3.connect(db)
    with c:
        c.execute("ALTER TABLE connection_grants DROP COLUMN app_mark")
    c.close()
    storage._SCHEMA_READY.clear()       # as after a restart
    again = Store(db)
    assert again.connection_granted(KIT, ROBIN, OWN)
    again.grant_connection(ROBIN, KIT, OWN, app_mark="m")


def test_the_owners_yes_while_the_app_is_replaced(shared, base, monkeypatch):  # noqa: F811
    from neo.domain import access_requests as ar
    from neo.web.tests.test_app_asked_for import _Thread
    row = ar.create(_Thread(), requester=KIT, task_number=1, rid=OWN, resource="connection", scope="standing")
    real = ar._open_note

    def slow(*a, **k):
        _renew(shared)
        return real(*a, **k)
    monkeypatch.setattr(ar, "_open_note", slow)
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=ROBIN, decision="approve", scope="standing", store=base)
    assert conns.shared_use_approved(KIT, OWN) is False
    assert not base.connection_granted(KIT, ROBIN, OWN)


def _took(base, monkeypatch):
    monkeypatch.setattr(past_use, "_evidence", lambda *a: {(OWN, KIT): NOW - 50})
    past_use.at_startup(base)


def test_past_use_of_a_deleted_app_is_no_question_about_the_next(shared, base, monkeypatch):  # noqa: F811
    from neo.domain import access_requests as ar
    _took(base, monkeypatch)
    assert [p["person"] for p in past_use.waiting_for(ROBIN)] == [KIT]
    _renew(shared)
    assert past_use.waiting_for(ROBIN) == []
    with pytest.raises(ar.AccessRequestError):
        past_use.answer(base, me=ROBIN, slug=OWN, person=KIT, yes=True)
    assert conns.shared_use_approved(KIT, OWN) is False


def test_past_use_is_answered_for_the_app_there_is(shared, base, monkeypatch):  # noqa: F811
    _took(base, monkeypatch)
    past_use.answer(base, me=ROBIN, slug=OWN, person=KIT, yes=True)
    assert conns.shared_use_approved(KIT, OWN) is True


def test_a_past_use_list_from_before_marks(shared, base, monkeypatch):  # noqa: F811
    _took(base, monkeypatch)
    with base._conn() as c:
        c.execute("ALTER TABLE connection_past_use DROP COLUMN app_mark")
    assert past_use.waiting_for(ROBIN) == []
    _unnumbered(shared)
    assert [p["person"] for p in past_use.waiting_for(ROBIN)] == [KIT]


# --- a service being installed ------------------------------------------------

def test_an_install_begun_for_the_old_app_stops(frozen, monkeypatch):
    from neo.domain import app_leftovers as al
    monkeypatch.setattr(al, "_gone", lambda p: True)
    begun = al.claim_data(SLUG)
    assert al.own_data(SLUG, begun) == begun
    _again(frozen)
    al.claim_data(SLUG)
    with pytest.raises(ValueError, match="registered again"):
        al.own_data(SLUG, begun)
