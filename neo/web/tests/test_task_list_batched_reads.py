"""GET /api/tasks reads its page in O(1) connections.

Measured on prod's live database, read-only: the list took ~850ms, and ~0.5s
of that was ``get_task`` called once per task (~240 per load), each on a FRESH
connection. On a database with 137 tables and 172 indexes, the first statement
on every new connection re-parses the schema (~2ms), while the primary-key
read itself is ~0.03ms. Another ~0.3s was a regex per (task x logo-domain) pair
in ``org_logos.known_org_domain``. Batched + word-set: ~220ms, same bytes.
"""
from __future__ import annotations

import re
import time

import pytest

from neo.core import storage
from neo.web import org_logos, org_settings
from neo.web.routes import api

ALEX = "alex@example.com"
OTHER = "teammate@example.com"


def _task(st, *, owner, n, message="hello"):
    num, _ = st.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=message, now=int(time.time()) + n,
        task_kind="dm_claude", owner_email=owner,
    )
    return num


@pytest.fixture()
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    return storage.Store(tmp_path / "state.db")


# --- the batched read is get_task, many times over ---------------------------

def test_get_tasks_equals_get_task_per_number(st):
    nums = [_task(st, owner=ALEX, n=i, message=f"task {i}") for i in range(7)]
    got = st.get_tasks(nums + [999999, None, nums[0]])
    assert sorted(got) == sorted(nums)            # missing/None dropped, dupes once
    for n in nums:
        assert got[n] == st.get_task(n)
    assert st.get_tasks([]) == {}


def test_get_tasks_chunks_past_the_in_list_size(st):
    nums = [_task(st, owner=ALEX, n=i) for i in range(510)]
    assert sorted(st.get_tasks(nums)) == sorted(nums)


def test_scoped_get_tasks_applies_exactly_get_tasks_gate(st):
    mine = _task(st, owner=OTHER, n=1)
    theirs = _task(st, owner=ALEX, n=2)
    legacy = _task(st, owner=None, n=3)            # NULL owner: primary only
    nums = [mine, theirs, legacy]

    def same_gate(scoped):
        batched = scoped.get_tasks(nums)
        single = {n: scoped.get_task(n) for n in nums if scoped.get_task(n)}
        assert batched == single
        return set(batched)

    assert same_gate(st.for_owner(OTHER)) == {mine}
    assert same_gate(st.for_owner(ALEX)) == {theirs, legacy}
    st.share_task(theirs, OTHER, shared_by=ALEX)
    assert same_gate(st.for_owner(OTHER)) == {mine, theirs}


# --- the list itself: connections do not grow with the page -------------------

class _Req:
    def __init__(self, store):
        class _S:
            pass
        self.app = _S()
        self.app.state = _S()
        self.app.state.store = store
        self.query_params = {}
        self.headers = {}


def _conns_for_list(st, monkeypatch, n_tasks: int) -> tuple[int, dict]:
    for i in range(n_tasks):
        _task(st, owner=OTHER, n=1000 * n_tasks + i)
    monkeypatch.setattr(api, "_scope", lambda req: OTHER)
    org_logos._forget_ok_domains()
    real = storage.Store._conn
    count = {"n": 0}

    def counting(self):
        count["n"] += 1
        return real(self)

    monkeypatch.setattr(storage.Store, "_conn", counting)
    import json
    body = json.loads(api._api_tasks_body(_Req(st)))
    monkeypatch.setattr(storage.Store, "_conn", real)
    return count["n"], body


def test_the_task_list_does_not_open_a_connection_per_task(st, monkeypatch):
    small, body_small = _conns_for_list(st, monkeypatch, 5)
    big, body_big = _conns_for_list(st, monkeypatch, 60)
    assert len(body_small["tasks"]) == 5 and len(body_big["tasks"]) == 65
    # 13x the tasks; the connection count must not scale with them.
    assert big - small < 10, f"{small} connections for 5 tasks, {big} for 65"


# --- known_org_domain: the word set is the old regex, exactly ------------------

def _old_known_org_domain(domains, internal, text):
    low = text.lower()
    for d in domains:
        if (d or "").lower() in internal or org_logos._is_tool_domain(d):
            continue
        stem = re.sub(r"[^a-z0-9]", "", (d or "").split(".")[0])
        if len(stem) >= 4 and re.search(rf"\b{re.escape(stem)}\b", low):
            return d
    return None


DOMAINS = ["org7.example", "read.ai", "globex.com", "acme-corp.com", "initech.io",
           "acme.com", "x.com", "co2group.org", "café.fr", "abcd.net"]
TEXTS = [
    "Weekly sync with Globex", "already ready to read", "ACME_corp kickoff",
    "acme-corp renewal", "acme corp", "Initech/Globex call", "globex.", "(acme)",
    "globexes", "co2group intro", "café latte", "abcd_efg abcd", "globex internal",
    "Globexé sync", "acme2 demo", "", "   ", "ĀcmeGlobex", "re: ACME, Initech",
]


@pytest.mark.parametrize("text", TEXTS)
def test_known_org_domain_matches_the_old_regex(text, monkeypatch):
    internal = {"org7.example"}
    monkeypatch.setattr(org_settings, "internal_domains", lambda db=None: internal)
    monkeypatch.setattr(org_logos, "_ok_domains", lambda store: DOMAINS)
    assert org_logos.known_org_domain(object(), text) == \
        _old_known_org_domain(DOMAINS, internal, text), text


def test_the_recorders_own_logo_does_not_hide_a_clients(monkeypatch):
    monkeypatch.setattr(org_settings, "internal_domains", lambda db=None: set())
    monkeypatch.setattr(org_logos, "_recorder_hosts", lambda: ("notes.example",))
    monkeypatch.setattr(org_logos, "_ok_domains", lambda store: ["notes.example", "acme.com"])
    assert org_logos.known_org_domain(object(), "Notes on the Acme contract") == "acme.com"
