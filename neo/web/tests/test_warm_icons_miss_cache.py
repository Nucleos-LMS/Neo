"""warm_icons must not re-pay a Claude logo lookup for a domain that already missed.

Regression: a failed/"LOGO_URL: none" lookup was never
cached, so every 15-min poll re-ran a ~$0.12 Claude turn per such domain.
"""
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest  # noqa: E402
from neo.web import automations, org_logos  # noqa: E402


class _Store:
    db_path = "warm-icons-miss-test"

    def __init__(self, n):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.n = n

    @contextmanager
    def _conn(self):
        yield self.db
        self.db.commit()

    def list_recent_tasks(self, limit=80):
        return [{"task_number": i} for i in range(self.n)]

    def get_task(self, num):
        return {"task_number": num, "user_message": "", "owner_email": "a@b.com"}


@pytest.fixture
def env(monkeypatch):
    calls = []

    class R:
        final_text = "LOGO_URL: none"

    def fake_batch(runner, **kw):
        calls.append(kw["prompt"])
        return R()

    monkeypatch.setattr(automations, "_run_batch", fake_batch)
    monkeypatch.setattr(org_logos, "task_domain", lambda s, t: f"d{t['task_number']}.example.com")
    monkeypatch.setattr(org_logos, "resolve", lambda *a, **k: None)
    org_logos._TABLE_READY.discard("warm-icons-miss-test")
    return calls


def test_failed_lookup_not_retried_next_poll(env):
    store = _Store(1)
    automations.warm_icons(store, runner=object())
    automations.warm_icons(store, runner=object())
    assert len(env) == 1


def test_retried_after_ttl(env, monkeypatch):
    store = _Store(1)
    automations.warm_icons(store, runner=object())
    real = org_logos.time.time()
    monkeypatch.setattr(org_logos.time, "time", lambda: real + org_logos.BRAIN_MISS_TTL + 5)
    automations.warm_icons(store, runner=object())
    assert len(env) == 2


def test_per_poll_cap_holds_and_backlog_drains(env):
    store = _Store(10)
    automations.warm_icons(store, runner=object())
    cap = automations.MAX_CLAUDE_LOGO_LOOKUPS_PER_POLL
    assert len(env) == cap
    automations.warm_icons(store, runner=object())
    assert len(env) == 2 * cap  # next poll takes the next domains, not the same ones
