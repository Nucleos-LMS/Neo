import threading
import time

from neo.web import neo_aggregator as agg


def _reset():
    agg._HOME_CACHE.clear()
    agg._HOME_INFLIGHT.clear()


def test_concurrent_same_viewer_builds_once(monkeypatch):
    _reset()
    calls = []

    def fake(*, store, user_email):
        calls.append(user_email)
        time.sleep(0.2)
        return {"u": user_email}

    monkeypatch.setattr(agg, "home_summary", fake)
    out = []
    ts = [threading.Thread(target=lambda: out.append(
        agg.home_summary_cached(store=None, user_email="A@x.com"))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1 and len(out) == 6


def test_cache_hit_then_expiry(monkeypatch):
    _reset()
    n = []
    monkeypatch.setattr(agg, "home_summary", lambda *, store, user_email: n.append(1) or {"n": len(n)})
    a = agg.home_summary_cached(store=None, user_email="a@x.com")
    b = agg.home_summary_cached(store=None, user_email="a@x.com")
    assert a is b and len(n) == 1
    c = agg.home_summary_cached(store=None, user_email="a@x.com", ttl=0)
    assert len(n) == 2 and c is not a


def test_two_users_never_share_home(monkeypatch):
    _reset()
    monkeypatch.setattr(agg, "home_summary", lambda *, store, user_email: {"owner": user_email})
    a = agg.home_summary_cached(store=None, user_email="a@x.com")
    b = agg.home_summary_cached(store=None, user_email="b@x.com")
    assert a["owner"] == "a@x.com" and b["owner"] == "b@x.com"
    assert agg.home_summary_cached(store=None, user_email="B@X.com")["owner"] == "b@x.com"


def test_failed_build_not_cached(monkeypatch):
    _reset()
    state = {"n": 0}

    def fake(*, store, user_email):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("boom")
        return {"ok": 1}

    monkeypatch.setattr(agg, "home_summary", fake)
    try:
        agg.home_summary_cached(store=None, user_email="a@x.com")
        assert False
    except RuntimeError:
        pass
    assert agg.home_summary_cached(store=None, user_email="a@x.com") == {"ok": 1}
