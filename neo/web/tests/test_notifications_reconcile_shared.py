"""GET /api/notifications shares ONE reconcile across concurrent polls.

Loopback measurement before this change: /api/notifications c=1 0.50s,
c=10 p50 3.97s, c=30 p50 15.3s. Every poll ran notify_user.reconcile_open
(a connect+query per open bell row, 66 on the owner's bell), and concurrent
polls serialized. These tests pin the shape that fixes it:

  * N parallel polls for one user -> reconcile_open runs ONCE;
  * the polls that waited report the badge AFTER that pass (honest badge,
    never a count taken mid-reconcile);
  * a fresh pass is reused for the TTL, then a real pass runs again;
  * mark-read drops the TTL, so the next poll reconciles for real;
  * two users never share a pass.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from neo.core import notify_user as nu  # noqa: E402
from neo.core.storage import Store  # noqa: E402

OWNER = "boss@example.com"
TOBY = "toby@example.com"
NOW = 1_790_000_000


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


class _SlowReconcile:
    """Stands in for reconcile_open: slow, counts calls, and closes every
    open row of the user it was called for (so the badge drops to 0 only
    once a pass has really finished)."""

    def __init__(self, delay: float = 0.3):
        self.delay = delay
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, store, to_email, **_kw):
        with self._lock:
            self.calls.append(to_email)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay)
            base = store._base if hasattr(store, "_base") else store
            ids = [int(r["id"]) for r in base.list_open_notifications(to_email)]
            return base.resolve_notifications(to_email, ids=ids,
                                              reason="test", now=NOW + 5)
        finally:
            with self._lock:
                self.active -= 1


@pytest.fixture
def slow(monkeypatch):
    fake = _SlowReconcile()
    monkeypatch.setattr(nu, "reconcile_open", fake)
    monkeypatch.setenv("NEO_NOTIF_RECONCILE_TTL_SECS", "20")
    return fake


def _client(store, monkeypatch, who=lambda: OWNER):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import api as api_mod

    monkeypatch.setattr(api_mod, "_user_from_session",
                        lambda request: {"email": who()})
    app = FastAPI()
    app.state.store = store
    app.include_router(api_mod.router)
    return TestClient(app)


def test_parallel_polls_run_one_reconcile_and_all_see_its_result(slow, monkeypatch):
    s = _store()
    for i in range(3):
        s.add_notification(user_email=OWNER, kind="approval", title=f"a{i}",
                           now=NOW, ref=f"card:c{i}", task_number=1)
    assert s.count_unread_notifications(OWNER) == 3
    c = _client(s, monkeypatch)
    n = 12
    barrier = threading.Barrier(n)

    def poll(_):
        barrier.wait()
        r = c.get("/api/notifications")
        assert r.status_code == 200
        return r.json()["unread_count"]

    with ThreadPoolExecutor(max_workers=n) as ex:
        counts = list(ex.map(poll, range(n)))
    assert len(slow.calls) == 1, (
        f"{n} concurrent polls ran reconcile_open {len(slow.calls)} times")
    assert slow.max_active == 1
    # Honest badge: nobody counted while the pass was half done.
    assert counts == [0] * n


def test_shared_helper_single_flight_direct(slow):
    s = _store()
    n = 8
    barrier = threading.Barrier(n)

    def go(_):
        barrier.wait()
        return nu.reconcile_open_shared(s, OWNER)

    with ThreadPoolExecutor(max_workers=n) as ex:
        list(ex.map(go, range(n)))
    assert len(slow.calls) == 1


def test_fresh_pass_is_reused_then_expires(slow):
    s = _store()
    nu.reconcile_open_shared(s, OWNER)
    nu.reconcile_open_shared(s, OWNER)
    nu.reconcile_open_shared(s, OWNER.upper())  # same user, any case
    assert len(slow.calls) == 1
    # ttl=0: nothing is fresh, every call runs a real pass.
    nu.reconcile_open_shared(s, OWNER, ttl=0)
    assert len(slow.calls) == 2


def test_ttl_env_zero_disables_sharing(slow, monkeypatch):
    monkeypatch.setenv("NEO_NOTIF_RECONCILE_TTL_SECS", "0")
    slow.delay = 0
    s = _store()
    for _ in range(3):
        nu.reconcile_open_shared(s, OWNER)
    assert len(slow.calls) == 3


def test_invalidate_forces_a_real_pass(slow):
    s = _store()
    slow.delay = 0
    nu.reconcile_open_shared(s, OWNER)
    nu.invalidate_reconcile(s, OWNER)
    nu.reconcile_open_shared(s, OWNER)
    assert len(slow.calls) == 2


def test_mark_read_drops_the_ttl(slow, monkeypatch):
    slow.delay = 0
    s = _store()
    m = s.add_notification(user_email=OWNER, kind="mention", title="m", now=NOW)
    c = _client(s, monkeypatch)
    c.get("/api/notifications")
    c.get("/api/notifications")
    assert len(slow.calls) == 1
    c.post("/api/notifications/read", json={"ids": [m]})
    c.get("/api/notifications")
    assert len(slow.calls) == 2


def test_users_and_stores_do_not_share_a_pass(slow):
    slow.delay = 0
    s1, s2 = _store(), _store()
    nu.reconcile_open_shared(s1, OWNER)
    nu.reconcile_open_shared(s1, TOBY)
    nu.reconcile_open_shared(s2, OWNER)
    assert slow.calls == [OWNER, TOBY, OWNER]


def test_a_failing_pass_never_raises(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(nu, "reconcile_open", boom)
    assert nu.reconcile_open_shared(_store(), OWNER) == 0
