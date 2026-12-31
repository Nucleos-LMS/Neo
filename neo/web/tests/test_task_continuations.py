"""Task continuations: the engine's contract and the turn-scoped route.

The three rules the design refuses to get wrong, each pinned here:
one firing per row, no count limit on a chain, and registration that can wake ONLY the token's own task. Paths are
relative to __file__ — the promotion gate runs this suite in a detached
worktree, and a hardcoded install path would test the DEPLOYED tree
instead of the candidate.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import continuations as C  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import turn_store as R  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")


def _store():
    from neo.core.storage import Store
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn1, _ = st.get_or_create_task(thread_ts="web-a", session_uuid="u1", conversation_id=None,
                                   local_task_id="web-a", user_message="alex's regression", now=1000,
                                   task_kind="dm_claude", owner_email=ALEX)
    tn2, _ = st.get_or_create_task(thread_ts="web-b", session_uuid="u2", conversation_id=None,
                                   local_task_id="web-b", user_message="harp's sweep", now=1001,
                                   task_kind="dm_claude", owner_email=HARP)
    st.add_invited_user(ALEX, role="super_admin"); st.set_user_role(ALEX, "super_admin")
    st.add_invited_user(HARP, role="member"); st.set_user_role(HARP, "member")
    return st, tn1, tn2


# --- the engine: schedule validation --------------------------------------

def test_schedule_validates_its_contract():
    st, tn1, _ = _store()
    with pytest.raises(C.ContinuationError):
        C.schedule(st, user_email=ALEX, task_number=tn1, directive="  ",
                   deadline_secs=600, now=1500)
    with pytest.raises(C.ContinuationError):
        C.schedule(st, user_email=ALEX, task_number=tn1, directive="x",
                   deadline_secs=C.MIN_DEADLINE_SECS - 1, now=1500)
    with pytest.raises(C.ContinuationError):
        C.schedule(st, user_email=ALEX, task_number=tn1, directive="x",
                   deadline_secs=C.MAX_DEADLINE_SECS + 1, now=1500)
    with pytest.raises(C.ContinuationError):
        C.schedule(st, user_email=ALEX, task_number=tn1, directive="x",
                   deadline_secs=600, wait_file="relative/DONE", now=1500)
    row = C.schedule(st, user_email=ALEX, task_number=tn1,
                     directive="post results, launch wave 6",
                     deadline_secs=600, wait_file="/tmp/nope-DONE", now=1500)
    assert row["deadline_at"] == 2100
    stored = st.get_continuation(row["id"])
    assert stored["status"] == "pending" and stored["task_number"] == tn1


def test_schedule_has_no_count_limit_and_old_exhausted_rows_do_not_block():
    st, tn1, _ = _store()
    for i in range(60):
        cid = st.create_continuation(user_email=ALEX, task_number=tn1,
                                     directive=f"w{i}", deadline_at=2000, now=1500)
        assert st.mark_continuation(cid, status="fired", trigger="deadline",
                                    fired_at=1600)
    with st._conn() as c:  # rows written by the old cap
        c.execute("UPDATE task_continuations SET status = 'exhausted' "
                  "WHERE id % 2 = 0")
    row = C.schedule(st, user_email=ALEX, task_number=tn1, directive="one more",
                     deadline_secs=600, now=1700)
    assert st.get_continuation(row["id"])["status"] == "pending"


# --- the engine: fire_due triggers and one-firing -------------------------

def test_fire_due_deadline_file_and_one_firing(tmp_path):
    st, tn1, _ = _store()
    marker = tmp_path / "DONE"
    a = C.schedule(st, user_email=ALEX, task_number=tn1, directive="deadline one",
                   deadline_secs=100, now=1000)["id"]
    b = C.schedule(st, user_email=ALEX, task_number=tn1, directive="file one",
                   deadline_secs=3600, wait_file=str(marker), now=1000)["id"]
    fired = []
    deliver = lambda row, trig: fired.append((row["id"], trig)) or True  # noqa: E731
    assert C.fire_due(st, deliver, now=1050) == 0, "nothing due yet"
    assert C.fire_due(st, deliver, now=1100) == 1
    assert fired == [(a, "deadline")]
    marker.write_text("done")
    assert C.fire_due(st, deliver, now=1200) == 1
    assert fired[-1] == (b, "file"), "file appearance fires before the deadline"
    # one firing per row: a second sweep re-delivers nothing
    assert C.fire_due(st, deliver, now=9999999) == 0
    assert st.get_continuation(a)["status"] == "fired"


def test_fire_due_pid_exit_and_undelivered_stays_pending():
    st, tn1, _ = _store()
    import subprocess
    proc = subprocess.Popen(["sleep", "30"])
    cid = C.schedule(st, user_email=ALEX, task_number=tn1, directive="pid watch",
                     deadline_secs=3600, wait_pid=proc.pid, now=1000)["id"]
    assert C.fire_due(st, lambda r, t: True, now=1010) == 0, "live PID is not due"
    proc.kill(); proc.wait()
    # delivery failure leaves the row pending — a wake nobody got has not happened
    assert C.fire_due(st, lambda r, t: False, now=1020) == 0
    assert st.get_continuation(cid)["status"] == "pending"
    seen = []
    assert C.fire_due(st, lambda r, t: seen.append(t) or True, now=1030) == 1
    assert seen == ["pid"]


def test_fire_due_delivers_every_due_wake_however_many_have_fired():
    st, tn1, _ = _store()
    for i in range(30):
        cid = st.create_continuation(user_email=ALEX, task_number=tn1,
                                     directive=f"w{i}", deadline_at=2000, now=1500)
        st.mark_continuation(cid, status="fired", trigger="deadline", fired_at=1600)
    nxt = st.create_continuation(user_email=ALEX, task_number=tn1,
                                 directive="next", deadline_at=1700, now=1500)
    delivered = []
    assert C.fire_due(st, lambda r, t: delivered.append(r["id"]) or True,
                      now=1800) == 1
    assert delivered == [nxt] and st.get_continuation(nxt)["status"] == "fired"


# --- the route: a wake may target only the token's own task ----------------

class _Req:
    def __init__(self, store, payload, token=None, host="127.0.0.1"):
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self.client = types.SimpleNamespace(host=host)
        self.headers = {tp.HEADER: token} if token else {}
        self.url = types.SimpleNamespace(path="/internal/turn/store")
        self._payload = payload

    async def json(self):
        return self._payload


def _call(st, payload, token=None):
    resp = asyncio.run(R.turn_store_call(_Req(st, payload, token)))
    if isinstance(resp, dict):
        return 200, resp
    return resp.status_code, json.loads(resp.body)


def test_route_create_binds_to_token_and_pins_the_tokens_task():
    st, tn1, tn2 = _store()
    # payload naming ANOTHER task (even a visible one) is refused
    code, out = _call(st, {"cmd": "create_continuation", "task_number": tn1,
                           "directive": "x", "deadline_secs": 600},
                      tp.mint(tn2, HARP))
    assert code == 403 and out["error"] == "continuation_not_this_turns_task"
    assert st.list_turn_audit(event="turn_store_cont_wrong_task")
    # payload-named user_email is ignored; omitted task defaults to the token's
    code, out = _call(st, {"cmd": "create_continuation", "user_email": ALEX,
                           "directive": "post wave results", "deadline_secs": 600},
                      tp.mint(tn2, HARP))
    assert code == 200, out
    row = st.get_continuation(int(out["result"]["id"]))
    assert row["user_email"] == HARP and row["task_number"] == tn2
    # engine validation surfaces as a 400 with the real message
    code, out = _call(st, {"cmd": "create_continuation", "directive": "x",
                           "deadline_secs": 5}, tp.mint(tn2, HARP))
    assert code == 400 and "deadline_secs" in out["error"]


def test_route_list_and_cancel_see_only_the_tokens_own_rows():
    st, tn1, tn2 = _store()
    alexs = st.create_continuation(user_email=ALEX, task_number=tn1,
                                   directive="alex's", deadline_at=2000, now=1500)
    code, out = _call(st, {"cmd": "create_continuation", "directive": "harp's",
                           "deadline_secs": 600}, tp.mint(tn2, HARP))
    assert code == 200
    devons = int(out["result"]["id"])
    code, out = _call(st, {"cmd": "list_continuations", "user_email": ALEX},
                      tp.mint(tn2, HARP))
    assert code == 200
    assert [r["id"] for r in out["result"]] == [devons], \
        "a payload-named user_email must not widen the list"
    code, out = _call(st, {"cmd": "cancel_continuation", "continuation_id": alexs},
                      tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is False
    assert st.get_continuation(alexs)["status"] == "pending"
    code, out = _call(st, {"cmd": "cancel_continuation", "continuation_id": devons},
                      tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is True
    assert st.get_continuation(devons)["status"] == "canceled"
