"""Tests for the Layer-4 anti-pattern monitor (test-framework-phase1).

Stubs every external dep (journalctl, Slack post) so the scan/alert logic
is exercised in isolation, including the acceptance-4 requirement: a triage
post saying "MCP starvation detected" must produce an alert to the test
channel — and never to Alex's DM.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "tools"))

import anti_pattern_monitor as apm  # noqa: E402
from neo.core.storage import Store  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


_DISK_OK = {"disk_free_gb": 100.0, "disk_pct_free": 50.0, "disk_low": False}


@pytest.fixture(autouse=True)
def hygiene(monkeypatch):
    """run_monitor also cleans this machine's /tmp and reads its disk. In a
    test that would delete the files of whoever runs it, and fail on a full
    disk. The clean-up itself is tested in test_box_hygiene.py."""
    import box_hygiene

    seen = {"calls": 0, "disk": dict(_DISK_OK)}

    def run(**_):
        seen["calls"] += 1
        nothing = {"removed": [], "freed_mb": 0.0}
        return {"tmp": nothing, "workspaces": nothing, "disk_after": seen["disk"]}

    monkeypatch.setattr(box_hygiene, "run", run)
    return seen


# ---- scan_text -------------------------------------------------------------

def test_scan_text_matches_substrings_case_insensitively():
    text = "line one\nWARN: MCP STARVATION detected at init\nfine line"
    hits = apm.scan_text(text, apm.LOG_ANTI_PATTERNS)
    assert any(pat == "MCP starvation" for pat, _ in hits)
    # excerpt is the full matching line
    assert any("MCP STARVATION" in line for _, line in hits)


def test_scan_text_clean_returns_empty():
    assert apm.scan_text("all systems nominal\n200 OK", apm.LOG_ANTI_PATTERNS) == []


def test_scan_text_blank_input():
    assert apm.scan_text("", apm.LOG_ANTI_PATTERNS) == []


# ---- scan_journals (stub runner) ------------------------------------------

def test_scan_journals_names_service_for_match():
    logs = {
        "neo-triage.service": "No module named claude_agent_sdk\n",
        "neo-slack.service": "everything fine\n",
    }

    def runner(argv):
        # argv = ["journalctl", "-u", <svc>, ...]
        svc = argv[argv.index("-u") + 1]
        return logs.get(svc, "")

    matches = apm.scan_journals(
        ["neo-triage.service", "neo-slack.service"], runner=runner
    )
    assert len(matches) == 1
    assert matches[0].source == "neo-triage.service"
    assert matches[0].pattern == "No module named"


def test_tail_journal_swallows_runner_errors():
    def boom(argv):
        raise RuntimeError("journalctl exploded")

    assert apm.tail_journal("neo-slack.service", runner=boom) == ""


# ---- scan_tasks ------------------------------------------------------------

def _insert_task(store, *, summary, user_message="hello", age_secs=0):
    now = int(time.time()) - age_secs
    n, _ = store.get_or_create_task(
        thread_ts=f"test-{now}-{summary[:8]}",
        session_uuid="u",
        conversation_id=None,
        local_task_id=None,
        user_message=user_message,
        now=now,
        task_kind="triage",
    )
    store.update_task(n, summary=summary, now=now)
    return n


def test_scan_tasks_flags_user_facing_failure_phrase(store):
    _insert_task(store, summary=":robot_face: MCP starvation, work inbox unreachable")
    matches = apm.scan_tasks(store, since_secs=900)
    assert any(m.pattern == "MCP starvation" for m in matches)
    assert any("state.db tasks" in m.source for m in matches)


def test_scan_tasks_ignores_old_rows(store):
    _insert_task(store, summary="MCP starvation everywhere", age_secs=10_000)
    assert apm.scan_tasks(store, since_secs=900) == []


def test_scan_tasks_clean_summary(store):
    _insert_task(store, summary=":white_check_mark: All clear — 10 noise auto-archived")
    assert apm.scan_tasks(store, since_secs=900) == []


# ---- build_alert -----------------------------------------------------------

def test_build_alert_includes_count_excerpt_service_and_guidance():
    matches = [
        apm.Match(source="neo-triage.service", pattern="MCP starvation",
                  excerpt="WARN MCP starvation at init"),
    ]
    text = apm.build_alert(matches)
    assert "1 match" in text
    assert "neo-triage.service" in text
    assert "MCP starvation" in text
    assert "WARN MCP starvation at init" in text
    assert "Investigate" in text


# ---- post_alert guard rails ------------------------------------------------

def test_post_alert_refuses_primary_dm(monkeypatch):
    # The protected DM is configuration (NEO_DM_CHANNEL), not a code literal.
    monkeypatch.setattr(apm, "PRIMARY_DM", "D0PRIMARY")
    calls = []
    ok = apm.post_alert(
        "x", channel=apm.PRIMARY_DM, token="t",
        poster=lambda c, t, k: calls.append(c) or True,
    )
    assert ok is False
    assert calls == []  # poster never invoked


def test_post_alert_refuses_when_channel_missing():
    calls = []
    ok = apm.post_alert("x", channel=None, token="t",
                        poster=lambda c, t, k: calls.append(c) or True)
    assert ok is False
    assert calls == []


def test_post_alert_posts_to_valid_channel():
    calls = []
    ok = apm.post_alert(
        "x", channel="C_TEST_MONITOR", token="t",
        poster=lambda c, t, k: (calls.append((c, t)), True)[1],
    )
    assert ok is True
    assert calls and calls[0][0] == "C_TEST_MONITOR"


# ---- run_monitor end-to-end (acceptance 4) --------------------------------

def test_run_monitor_alerts_on_triage_mcp_starvation_post(store):
    """Acceptance 4: a triage post saying 'MCP starvation detected' must
    produce an alert to the test channel."""
    _insert_task(store, summary="MCP starvation detected, retrying")
    posted = {}

    def poster(channel, text, token):
        posted["channel"] = channel
        posted["text"] = text
        return True

    n = apm.run_monitor(
        services=[],            # no journals in this scenario
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=lambda: [],
        poster=poster,
    )
    assert n >= 1
    assert posted["channel"] == "C_TEST_MONITOR"
    assert "MCP starvation" in posted["text"]


def test_run_monitor_never_posts_to_primary_dm(store, monkeypatch):
    monkeypatch.setattr(apm, "PRIMARY_DM", "D0PRIMARY")
    _insert_task(store, summary="MCP starvation detected")
    posted = []
    apm.run_monitor(
        services=[],
        channel=apm.PRIMARY_DM,
        token="t",
        store=store,
        service_sweeper=lambda: [],
        poster=lambda c, t, k: posted.append(c) or True,
    )
    assert posted == []  # refused — DM guard held


def test_run_monitor_clean_makes_no_post(store):
    _insert_task(store, summary=":white_check_mark: All clear")
    posted = []
    n = apm.run_monitor(
        services=[],
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=lambda: [],
        poster=lambda c, t, k: posted.append(c) or True,
    )
    assert n == 0
    assert posted == []


def test_a_full_disk_becomes_an_alert(store, hygiene):
    hygiene["disk"].update(disk_free_gb=1.5, disk_pct_free=2.0, disk_low=True)
    posted = []
    n = apm.run_monitor(
        services=[],
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=lambda: [],
        poster=lambda c, t, k: posted.append(t) or True,
    )
    assert n == 1 and hygiene["calls"] == 1
    assert "low_disk" in posted[0] and "1.5 GB free" in posted[0]


# ---- hosted app services ride the same 15-minute fire --------

def test_a_down_service_app_becomes_an_alert(store):
    """systemd cannot see a hang: Restart=always fires on process EXIT. The
    sweep is the only thing that notices, so its findings have to reach the
    same channel as everything else."""
    posted = {}
    n = apm.run_monitor(
        services=[],
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=lambda: [
            {"slug": "opsboard_dashboard", "port": 18500, "state": "down",
             "detail": "timed out; restart did not fix it (timed out)",
             "journal": "FATAL: password authentication failed"},
        ],
        poster=lambda c, t, k: posted.update(channel=c, text=t) or True,
    )
    assert n >= 1
    assert "opsboard_dashboard" in posted["text"]
    assert "password authentication failed" in posted["text"]


def test_a_healthy_sweep_does_not_make_a_post(store):
    posted = []
    n = apm.run_monitor(
        services=[],
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=lambda: [
            {"slug": "opsboard_dashboard", "port": 18500, "state": "healthy", "ms": 6},
            {"slug": "old_thing", "port": 18501, "state": "skipped",
             "detail": "unit is not enabled (removed or never installed)"},
        ],
        poster=lambda c, t, k: posted.append(c) or True,
    )
    assert n == 0 and posted == []


def test_a_sweep_that_blows_up_does_not_take_the_monitor_with_it(store):
    """The journal scan is the monitor's primary job. A best-effort extra
    that can abort the fire is worse than not having it."""
    _insert_task(store, summary="MCP starvation detected")
    posted = {}

    def boom():
        raise RuntimeError("systemd is on fire")

    n = apm.run_monitor(
        services=[],
        channel="C_TEST_MONITOR",
        token="t",
        store=store,
        service_sweeper=boom,
        poster=lambda c, t, k: posted.update(text=t) or True,
    )
    assert n >= 1 and "MCP starvation" in posted["text"]
