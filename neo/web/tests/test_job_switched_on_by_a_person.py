"""A running task may pause a scheduled job; switching one on is a person's tap."""
from __future__ import annotations

import pytest

from neo.core import turn_principal as tp
from neo.domain import scheduled_jobs as sj
from neo.web.tests.test_turn_token_human_taps import ALEX, _client, _h, _refused, app  # noqa: F401 - fixture

URL = "/api/scheduled-jobs/triage/enabled"


@pytest.fixture
def job(app):  # noqa: F811
    t = app.state._t
    sj.ensure_seeded(t["base"])
    return _client(app), _h(tp.mint(t["alex"], ALEX)), lambda: t["base"].get_scheduled_job("triage")["enabled"], t["base"]


@pytest.mark.parametrize("body", [{"enabled": True}, {}, [], {"enabled": "yes"}])
def test_a_super_admins_running_task_cannot_switch_a_job_on(job, body):
    c, h, on, base = job
    base.set_scheduled_job_enabled("triage", False, actor=ALEX)
    assert _refused(c.post(URL, headers=h, json=body))
    assert on() is False


def test_it_may_pause_one(job):
    c, h, on, _base = job
    r = c.post(URL, headers=h, json={"enabled": False})
    assert r.status_code == 200 and on() is False, r.text


def test_the_person_switches_it_on(job, monkeypatch):
    c, _h_, on, base = job
    from neo.web.routes import scheduled_jobs as routes
    monkeypatch.setattr(routes, "_require_super_admin", lambda request: (ALEX, None))
    base.set_scheduled_job_enabled("triage", False, actor=ALEX)
    r = c.post(URL, headers={"accept": "application/json"}, json={"enabled": True})
    assert r.status_code == 200 and on() is True, r.text
