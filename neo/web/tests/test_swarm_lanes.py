"""Swarm-from-inside-Neo guard rails.

The three rules the handoff names are each worth more than the happy path:
lanes never share a worktree, the parent's concurrency cap holds, and a lane
whose gate fails twice reports to the parent and stops. Every edge
(worktree cutter, cron, worker launch, store) is injected, so these tests
run with no git, no crontab and no claude binary.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

import swarm_lanes  # noqa: E402


class FakeStore:
    def __init__(self):
        self.tasks: list[dict] = []
        self.posts: list[tuple[int, str]] = []
        self._next = 9000

    def get_or_create_task(self, **kw):
        self._next += 1
        self.tasks.append(kw)
        return self._next, True

    def append_vulcan_message(self, *, task_number, body, **kw):
        self.posts.append((task_number, body))
        return len(self.posts)


def _fan(tmp_path, store, lanes=None, cap=2, cutter=None, cron=None):
    sd = tmp_path / "swarm"
    cut_names: list[str] = []

    def default_cutter(name):
        cut_names.append(name)
        d = tmp_path / "wt" / name
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    created = swarm_lanes.fan_out(
        sd, 3051, "alex@example.com",
        lanes or [{"name": "a", "brief": "Build A"},
                  {"name": "b", "brief": "Build B"},
                  {"name": "c", "brief": "Build C"}],
        cap,
        store=store,
        cut_worktree=cutter or default_cutter,
        install_cron=cron or (lambda d: None),
    )
    return sd, created, cut_names


# --------------------------------------------------------------- fan-out

def test_fan_out_creates_lane_per_task_with_own_worktree(tmp_path):
    store = FakeStore()
    crons: list[Path] = []
    sd, created, cut = _fan(tmp_path, store, cron=crons.append)

    assert sorted(created) == ["a", "b", "c"]
    # one worktree each, all distinct
    cwds = {v["cwd"] for v in created.values()}
    assert len(cwds) == 3 and sorted(cut) == ["a", "b", "c"]
    # one sub-task each, owned by the requester, kind swarm_lane
    assert len(store.tasks) == 3
    assert {t["task_kind"] for t in store.tasks} == {swarm_lanes.LANE_TASK_KIND}
    assert {t["owner_email"] for t in store.tasks} == {"alex@example.com"}
    assert len({v["subtask"] for v in created.values()}) == 3
    # layout on disk + cron installed once + parent told
    for name in "abc":
        d = sd / "lanes" / name
        assert (d / "BRIEF.md").read_text().startswith("Build")
        assert (d / "cwd").read_text().strip() == created[name]["cwd"]
    assert crons == [sd]
    assert len(store.posts) == 1 and store.posts[0][0] == 3051
    assert "3 lane(s)" in store.posts[0][1]


def test_fan_out_refuses_shared_worktree(tmp_path):
    store = FakeStore()
    shared = tmp_path / "one-tree"
    shared.mkdir()
    with pytest.raises(ValueError, match="already owned by another lane"):
        _fan(tmp_path, store, cutter=lambda name: str(shared))


def test_fan_out_refuses_duplicate_lane_names(tmp_path):
    with pytest.raises(ValueError, match="duplicate lane names"):
        _fan(tmp_path, FakeStore(),
             lanes=[{"name": "a", "brief": "x"}, {"name": "a", "brief": "y"}])


def test_fan_out_refuses_cap_below_one(tmp_path):
    with pytest.raises(ValueError, match="cap"):
        _fan(tmp_path, FakeStore(), cap=0)


# --------------------------------------------------------------- the cap

def _launches(sd, store, pids):
    """Run one tick with a fake launcher; return the lanes it launched."""
    launched: list[str] = []

    def launch(lane_dir, cfg):
        launched.append(lane_dir.name)
        return pids.pop(0)

    swarm_lanes.tick(sd, store=store, launch=launch, remove_cron=lambda d: None)
    return launched


def test_tick_launches_only_up_to_cap(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=2)
    # dead pids: anything launched stays "not alive", so the cap alone rules
    launched = _launches(sd, store, [999999991, 999999992, 999999993])
    assert len(launched) == 2, "cap=2 must stop the third lane this tick"


def test_tick_backfills_when_a_lane_finishes(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=2)
    # a and b run as this very process (alive via /proc); both count
    me = str(os.getpid())
    for name in ("a", "b"):
        (sd / "lanes" / name / "pid").write_text(me + "\n")
    assert _launches(sd, store, [999999990]) == [], "cap full — nothing launches"
    # a finishes: headroom appears, exactly c launches
    (sd / "lanes" / "a" / "DONE").write_text("shipped\n")
    assert _launches(sd, store, [999999990]) == ["c"]


def test_tick_never_relaunches_a_live_worker(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=3)
    me = str(os.getpid())
    (sd / "lanes" / "a" / "pid").write_text(me + "\n")
    launched = _launches(sd, store, [999999991, 999999992])
    assert "a" not in launched and sorted(launched) == ["b", "c"]
    assert (sd / "lanes" / "a" / "pid").read_text().strip() == me


# --------------------------------------------------------------- stop rules

def test_gate_failing_twice_blocks_lane_and_reports_to_parent(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=2)
    lane = sd / "lanes" / "a"
    assert swarm_lanes.record_gate_result(lane, False, store=store) is True
    assert not (lane / "DONE").exists(), "one strike is not out"
    assert swarm_lanes.record_gate_result(lane, False, store=store) is False
    done = (lane / "DONE").read_text()
    assert done.startswith("BLOCKED") and "gate failed 2 times" in done
    reports = [b for t, b in store.posts if t == 3051 and "stopped" in b]
    assert len(reports) == 1 and "`a`" in reports[0]
    # a confused worker calling gate a third time must not double-report
    assert swarm_lanes.record_gate_result(lane, False, store=store) is False
    reports = [b for t, b in store.posts if t == 3051 and "stopped" in b]
    assert len(reports) == 1, "_block must be idempotent"


def test_gate_success_never_counts_a_strike(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=2)
    lane = sd / "lanes" / "a"
    assert swarm_lanes.record_gate_result(lane, True, store=store) is True
    assert not (lane / "gate_fails").exists()


def test_tick_blocks_a_lane_already_at_the_gate_limit_once(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=3)
    (sd / "lanes" / "b" / "gate_fails").write_text("2\n")
    launched = _launches(sd, store, [999999991, 999999992])
    assert "b" not in launched, "a blocked lane must not relaunch"
    assert (sd / "lanes" / "b" / "DONE").read_text().startswith("BLOCKED")
    # idempotent: a second tick adds no second report
    before = len(store.posts)
    _launches(sd, store, [999999993, 999999994])
    after = [b for t, b in store.posts[before:] if "`b`" in b and "stopped" in b]
    assert after == []


def test_tick_blocks_after_max_attempts(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=3)
    (sd / "lanes" / "c" / "attempts").write_text(str(swarm_lanes.MAX_ATTEMPTS) + "\n")
    launched = _launches(sd, store, [999999991, 999999992])
    assert "c" not in launched
    assert "died" in (sd / "lanes" / "c" / "DONE").read_text()


# --------------------------------------------------------------- finish

def test_all_done_removes_cron_and_posts_summary_once(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=2)
    removed: list[Path] = []
    for name in "abc":
        (sd / "lanes" / name / "DONE").write_text(f"shipped {name}\n")
    swarm_lanes.tick(sd, store=store, launch=lambda d, c: 1,
                     remove_cron=removed.append)
    assert removed == [sd]
    summaries = [b for _, b in store.posts if "Swarm finished" in b]
    assert len(summaries) == 1 and "shipped b" in summaries[0]
    swarm_lanes.tick(sd, store=store, launch=lambda d, c: 1,
                     remove_cron=removed.append)
    assert len([b for _, b in store.posts if "Swarm finished" in b]) == 1


def test_status_feed_written_when_configured(tmp_path):
    store = FakeStore()
    sd, _, _ = _fan(tmp_path, store, cap=1)
    feed = tmp_path / "attachments" / "swarm_status.json"
    import json
    cfg = json.loads((sd / "config.json").read_text())
    cfg["status_feed"] = str(feed)
    (sd / "config.json").write_text(json.dumps(cfg))
    (sd / "lanes" / "a" / "DONE").write_text("shipped a\n")
    swarm_lanes.tick(sd, store=store, launch=lambda d, c: 999999990,
                     remove_cron=lambda d: None)
    data = json.loads(feed.read_text())
    states = {s["key"]: s["state"] for s in data["stages"]}
    assert states["a"] == "done" and len(data["stages"]) == 3
    assert data["done"] is False


# ------------------------------------------------- lane kind vs real schema

def test_lane_task_kind_is_accepted_by_the_real_schema(tmp_path, monkeypatch):
    """fan_out's task_kind must satisfy the live tasks.task_kind CHECK.

    The FakeStore above enforces nothing, which is how the original
    task_kind="swarm_lane" shipped: every real fan_out INSERT failed the
    CHECK on the live DB. Pin the value the tool uses
    against the real Store, and pin that the old value is still rejected
    (so this test provably catches a regression to it).
    """
    import sqlite3

    # The venv .pth pins the deployed repo; make sure neo.* resolves to the
    # tree THIS file lives in (the promotion gate runs suites in a detached
    # worktree, and the schema under test must be the candidate's).
    # Purge ONLY neo modules that resolved outside this tree, and through
    # monkeypatch so they come back after the test: an unconditional
    # ``del sys.modules[...]`` here also dropped every already-imported test
    # module and route module, so later files patched one copy of a module
    # while the app used a fresh one (tts_stream, transcribe_live and the
    # tenant-scope lint failed in CI only).
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo))
    for mod in [m for m in list(sys.modules) if m == "neo" or m.startswith("neo.")]:
        f = str(getattr(sys.modules[mod], "__file__", "") or "")
        if f and not f.startswith(str(repo)):
            monkeypatch.delitem(sys.modules, mod)
    from neo.core.storage import Store

    store = Store(tmp_path / "state.db")
    n, created = store.get_or_create_task(
        thread_ts="swarm-9-a-deadbeef",
        session_uuid="swarm-x",
        conversation_id="swarm-9",
        local_task_id="a",
        user_message="lane a",
        now=1,
        task_kind=swarm_lanes.LANE_TASK_KIND,
        owner_email="alex@example.com",
    )
    assert created and n > 0

    with pytest.raises(sqlite3.IntegrityError):
        store.get_or_create_task(
            thread_ts="swarm-9-b-deadbeef",
            session_uuid="swarm-y",
            conversation_id="swarm-9",
            local_task_id="b",
            user_message="lane b",
            now=1,
            task_kind="swarm_lane",
            owner_email="alex@example.com",
        )
