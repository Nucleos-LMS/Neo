"""The spend ledger's reason / system_job come from the router's Decision.

Every ``agent_turn`` row in prod was written
with reason=NULL, system_job=NULL, because the recorder read them off the
RESULT (RunResult / a ResultMessage) and no result ever carried them. A
15-minute untasked org turn could not be identified from the ledger. These
pin that a settled row carries the Decision's reason + system_job — whether
the Decision is passed, or only its attempt id rides the result.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from neo.core import spawn_options as so
from neo.core.storage import Store

WHO = "pat@example.net"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    (tmp_path / "creds").mkdir()
    for name in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):   # tests run inside a turn
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-ENVKEY" + "e" * 20)
    st = Store(tmp_path / "state.db")
    st.upsert_user(WHO)
    return st


def _rows(store):
    with sqlite3.connect(Path(store.db_path)) as c:
        return c.execute(
            "SELECT task_number, payer, reason, system_job, attempt_id "
            "FROM model_spend WHERE purpose='agent_turn' ORDER BY id").fetchall()


def _result(d, usd=0.12):
    # What runner.run hands the settle: attempt_id + payer from the Decision,
    # NOTHING about why — exactly the RunResult shape.
    return SimpleNamespace(attempt_id=d.attempt_id, payer=d.payer,
                           meter=d.meter, total_cost_usd=usd, cost_known=True)


def test_system_job_row_carries_the_decisions_reason_and_job(store):
    d = so.auth_env({}, None, store, system_job="triage")
    assert d.authorized and d.system_job == "triage"
    so.record_turn_cost(store, None, _result(d))
    [(tn, payer, reason, job, aid)] = _rows(store)
    assert tn is None and aid == d.attempt_id
    assert payer == "org"
    assert reason == d.reason == so.REASON_SYSTEM_JOB
    assert job == "triage"


def test_requester_row_carries_the_decisions_reason(store):
    # The untasked logo lookup shape: a requester, no task, org pays.
    d = so.auth_env({}, WHO, store)
    assert d.authorized and d.reason
    so.record_turn_cost(store, None, _result(d))
    [(_tn, payer, reason, job, _aid)] = _rows(store)
    assert payer == d.payer and reason == d.reason and job is None


def test_an_explicit_decision_wins_over_the_result(store):
    d = so.auth_env({}, None, store, system_job="swarm_review")
    res = {"total_cost_usd": 0.1, "attempt_id": "rm-derived",
           "reason": "made-up", "system_job": "made-up"}
    so.record_turn_cost(store, None, res, attempt_id="rm-derived",
                        decision=d)
    [(_tn, _payer, reason, job, aid)] = _rows(store)
    assert aid == "rm-derived"
    assert (reason, job) == (d.reason, "swarm_review")


def test_a_session_tag_snapshot_is_accepted(store):
    # neo_session keeps decision_tag(...) for the session's life and settles
    # each turn under a message-derived id.
    d = so.auth_env({}, None, store, system_job="triage")
    tag = so.decision_tag(so.attempt_of_env({so.ATTEMPT_ENV: d.attempt_id}))
    assert tag == {"payer": "org", "reason": d.reason, "system_job": "triage"}
    so.record_turn_cost(store, 7, {"total_cost_usd": 0.1}, attempt_id="rm-1",
                        decision=tag)
    [(tn, _payer, reason, job, _aid)] = _rows(store)
    assert (tn, reason, job) == (7, d.reason, "triage")


def test_decision_tag_never_carries_the_env(store):
    d = so.auth_env({}, None, store, system_job="triage")
    assert set(so.decision_tag(d)) == {"payer", "reason", "system_job"}
    assert "sk-ant" not in repr(so.decision_tag(d.attempt_id))
