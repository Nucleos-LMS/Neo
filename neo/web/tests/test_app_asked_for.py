"""A request for an app is about that registration of it, whatever the clock says."""
import sqlite3
import time

import pytest

from neo.web.tests.test_app_deleted_meanwhile import CO, MEMBER, _spec, people  # noqa: F401
from neo.web.tests.test_only_what_was_approved import (  # noqa: F401
    SOCIAL, _answer, _ask, app, out)


class _Thread:
    """What access_requests.create needs of a store."""
    def get_or_create_task(self, **k):
        return 7, True

    def append_vulcan_message(self, **k):
        return 1

    def get_task(self, n):
        return None

    def get_vulcan_draft(self, *a):
        return None


@pytest.fixture
def frozen(people, monkeypatch):  # noqa: F811
    from neo.domain import access_requests as ar
    now = 1_800_000_000
    monkeypatch.setattr(people.time, "time", lambda: now)
    monkeypatch.setattr(ar, "is_org_member", lambda e: True)
    people.add_app(_spec(), created_by=MEMBER)
    return people


def _file(**k):
    from neo.domain import access_requests as ar
    return ar.create(_Thread(), requester=CO, task_number=1, rid="acme_expense",
                     **{"resource": "app", "scope": "standing", **k})


@pytest.mark.parametrize("what", ["app", "app_owner"])
def test_made_again_within_the_same_second_is_another_app(frozen, what):
    from neo.domain import access_requests as ar
    row = _file(resource=what)
    before = frozen.record_stamp("acme_expense")
    frozen.remove_app("acme_expense", actor=MEMBER)
    with pytest.raises(ar.AccessRequestError):
        ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")
    frozen.add_app(_spec(), created_by=MEMBER)
    after = frozen.record_stamp("acme_expense")
    assert before[:2] == after[:2] and before != after
    with pytest.raises(ar.AccessRequestError) as e:
        ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")
    assert e.value.code == "app_replaced"
    assert frozen.list_shares("acme_expense") == [] and CO not in frozen.list_owners("acme_expense")
    new = _file(resource=what)               # asked again, it can be answered
    assert new["id"] != row["id"] and not new.get("duplicate")
    assert ar.decide(new["id"], clicker=MEMBER, decision="approve", scope="standing")["status"] == "approved"
    assert frozen.list_shares("acme_expense") == [CO]


def test_an_update_or_a_new_owner_keeps_the_request(frozen):
    from neo.domain import access_requests as ar
    row = _file()
    frozen.add_app({**_spec(), "display_name": "Another name"}, created_by=MEMBER)
    assert _file()["duplicate"]
    assert ar.decide(row["id"], clicker=MEMBER, decision="approve", scope="standing")["status"] == "approved"


def test_replaced_while_its_owner_was_read_is_asked_about_again(frozen, monkeypatch):
    """The owner that was read belongs to the app that is asked for."""
    from neo.domain import access_requests as ar
    real, hits = ar.deciders_of, []

    def slow(*a, **k):
        got = real(*a, **k)
        if not hits:
            hits.append(1)
            frozen.remove_app("acme_expense", actor=MEMBER)
            frozen.add_app(_spec(), created_by="eve@example.com")
        return got
    monkeypatch.setattr(ar, "deciders_of", slow)
    assert _file()["owner"] == "eve@example.com"


def test_an_app_registered_by_the_asking_is_the_app_that_was_asked_for(app, out, monkeypatch):  # noqa: F811
    """The record is made on first use and carries a later second than the asking."""
    from neo.domain import org_apps
    real, began = org_apps.add_app, []

    def late(*a, **k):
        began.append(int(time.time()))
        time.sleep(1.01 - time.time() % 1)
        return real(*a, **k)
    monkeypatch.setattr(org_apps, "add_app", late)
    r = _ask(app, slug=SOCIAL)
    assert org_apps.record_stamp(SOCIAL)[1] > began[0]
    r = _answer(app, r)
    assert r.status_code == 200, r.text


def test_a_record_from_before_keeps_its_stamp(frozen):
    """Stamps of it are saved in other places; an update leaves it alone too."""
    db = sqlite3.connect(frozen._db_path())
    with db:
        db.execute("UPDATE org_apps SET reg_id = NULL")
    db.close()
    assert frozen.record_stamp("acme_expense") == (MEMBER, 1_800_000_000)
    frozen.add_app({**_spec(), "display_name": "New"}, created_by=MEMBER)
    assert frozen.record_stamp("acme_expense") == (MEMBER, 1_800_000_000)
    assert frozen.list_specs(stamped=True)[0]["_stamp"] == (MEMBER, 1_800_000_000)
