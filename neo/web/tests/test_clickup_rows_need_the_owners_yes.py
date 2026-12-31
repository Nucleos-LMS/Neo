"""The org's ClickUp tasks are read with one shared sign-in. The task list
gave them to every member, whether or not its owner had said yes."""
import pytest

from neo.web import neo_aggregator as agg
from neo.web.tests.test_grants_borrow import (  # noqa: F401 - fixture
    ALEX, APP, GUEST, KIT, _answer, _as, _ask, app)


@pytest.fixture
def titles(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agg, "_fetch_clickup_rows", lambda **k: [
        {"id": "A1", "name": "Invented client ticket", "status": {"status": "open"}}])

    def seen(who):
        r = _as(app, who).get("/tasks?source=clickup", headers={"accept": "application/json"})
        assert r.status_code == 200, r.text
        return [t["title"] for t in r.json()["tasks"]]
    return seen


def test_a_member_sees_them_only_after_the_owner_said_yes(app, titles):  # noqa: F811
    assert titles(ALEX) == ["Invented client ticket"]
    assert titles(KIT) == [] and titles(GUEST) == []
    assert _answer(app, _ask(app)).status_code == 200
    assert titles(KIT) == ["Invented client ticket"]
    app.state.t_base.revoke_connection_grant(ALEX, KIT, APP)
    assert titles(KIT) == []
