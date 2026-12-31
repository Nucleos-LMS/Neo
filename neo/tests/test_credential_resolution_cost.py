"""The credential choke point asks about ONE app record, not all of them.

``connections._app_hidden_from`` runs on every wrapper call, from many threads
at once. Previously, it called ``org_apps.list_specs()`` — every record
with its shares and owners, 1 + 3N SQLite connections — to answer a question
about one slug. A Home card's refresh resolving one credential 42
times from 8 threads was 10,000 ``fcntl`` calls per query on one SQLite
file: the 600,000-context-switch convoy that stalled the web app's event loop at
boot and every five minutes after.

Mutation checks: route the lookup back through ``list_specs`` and the first
test's fail-open path turns the private app's refusal into None; drop the
memo and the second test counts two lookups.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest



@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "cost.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.delenv("ECHO_APP_HIDDEN_MEMO_SECS", raising=False)
    from neo.core import connections
    from neo.domain import org_apps
    importlib.reload(org_apps)
    importlib.reload(connections)
    org_apps.add_app({
        "slug": "acme_expense", "display_name": "Acme Expense",
        "kind": "api_key", "identity_mode": "org",
        "category": "Finance", "icon": "acme",
    }, created_by="alex@example.com")
    return org_apps, connections


def test_the_hidden_check_never_loads_every_app(env, monkeypatch):
    apps, conn = env

    def _boom(*a, **k):
        raise AssertionError("list_specs must not run per credential resolution")

    monkeypatch.setattr(apps, "list_specs", _boom)
    reason = conn._app_hidden_from("harper@example.com", "acme_expense")
    assert reason and "private" in reason.lower(), reason
    assert conn._app_hidden_from("alex@example.com", "acme_expense") is None
    assert conn._app_hidden_from("harper@example.com", "ms_graph") is None, (
        "a built-in has no record and is not our business")


def test_the_answer_is_memoised_for_the_burst(env, monkeypatch):
    apps, conn = env
    real = apps.visibility_facts
    lookups: list[str] = []

    def counted(slug):
        lookups.append(slug)
        return real(slug)

    monkeypatch.setattr(apps, "visibility_facts", counted)
    conn._app_hidden_from("harper@example.com", "acme_expense")
    conn._app_hidden_from("harper@example.com", "acme_expense")
    assert lookups == ["acme_expense"], "second call within the window hit the DB"
    # A zero window is a live lookup every time (the knob for a test that
    # changes a share and checks immediately).
    monkeypatch.setenv("ECHO_APP_HIDDEN_MEMO_SECS", "0")
    conn._app_hidden_from("harper@example.com", "acme_expense")
    assert len(lookups) == 2


def test_a_lookup_failure_is_not_memoised(env, monkeypatch):
    """Fail-open stays a per-call decision: a DB hiccup must not stick a
    'visible' answer for the window."""
    apps, conn = env
    real = apps.visibility_facts

    def _flaky(slug):
        raise RuntimeError("locked")

    monkeypatch.setattr(apps, "visibility_facts", _flaky)
    assert conn._app_hidden_from("harper@example.com", "acme_expense") is None
    monkeypatch.setattr(apps, "visibility_facts", real)
    reason = conn._app_hidden_from("harper@example.com", "acme_expense")
    assert reason and "private" in reason.lower(), (
        "the failed call was memoised as 'visible'")


def test_visibility_facts_is_one_record(env):
    apps, _ = env
    facts = apps.visibility_facts("acme_expense")
    assert facts == {"owner": "alex@example.com", "visibility": "private",
                     "shares": [], "group_shares": [], "co_owners": []}
    assert apps.visibility_facts("no_such_app") is None
