"""A promotion restart finishes Neo's in-flight turns instead of killing them.

Three promotions in one morning: each `systemctl restart`
of the session worker SIGTERMed the whole cgroup at once, the Claude children died
before the worker's drain ran ("session drain crashed", exit 143), and every
running turn was re-dispatched from scratch. The drain budget was also 70 s,
shorter than almost any turn. Three things have to agree for a drain to
work: the unit (signal the worker alone, wait long enough), the worker (wait
long enough), and the engine (do not time the restart out mid-drain).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
# Every shipped copy of the session-worker unit (fresh install + optional set).
UNITS = sorted((REPO / "neo" / "install" / "units").rglob("neo-sessions.service"))
WORKER = REPO / "neo" / "web" / "session_worker.py"
if str(REPO / "tools") not in sys.path:
    sys.path.insert(0, str(REPO / "tools"))


def _drain_default() -> float:
    m = re.search(r'DRAIN_SECS = float\(setting\("SESSION_DRAIN_SECS", "(\d+)"\)\)',
                  WORKER.read_text())
    assert m, "session_worker.DRAIN_SECS moved — re-pin"
    return float(m.group(1))


def test_the_worker_waits_long_enough_for_a_real_turn():
    assert _drain_default() >= 300, "a 70 s drain finished almost no turn"


def test_the_unit_signals_the_worker_alone_and_outwaits_the_drain():
    assert UNITS, "no neo-sessions.service shipped"
    for unit in UNITS:
        _check_unit(unit)


def _check_unit(unit: Path) -> None:
    text = unit.read_text()
    kill = re.search(r"^KillMode=(\S+)", text, re.M)
    assert kill and kill.group(1) == "mixed", (unit,
        "KillMode must be mixed: control-group SIGTERMs the Claude children "
        "with the worker and the drain has nothing left to wait for"
    )
    stop = re.search(r"^TimeoutStopSec=(\d+)", text, re.M)
    assert stop and float(stop.group(1)) >= _drain_default() + 60, (unit,
        "TimeoutStopSec must exceed the drain budget, or systemd kills the "
        "worker mid-drain"
    )


def test_the_engine_outwaits_the_sessions_drain(monkeypatch, tmp_path):
    import neo_promote as ep
    assert ep._restart_timeout("neo-sessions") >= _drain_default() + 60
    assert ep._restart_timeout("neo-web") == ep.RESTART_TIMEOUT_SECS

    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "p.jsonl")
    monkeypatch.setattr(ep, "SERVICES", ["neo-web", "neo-sessions"])
    seen: dict[str, float] = {}

    class _R:
        def __init__(self, out="", rc=0):
            self.stdout, self.stderr, self.returncode = out, "", rc

    def fake_run(argv, **kw):
        if argv[:4] == ["sudo", "-n", "systemctl", "restart"]:
            seen[argv[4]] = kw.get("timeout")
        if argv[:2] == ["systemctl", "is-active"]:
            return _R("active\n")
        return _R()

    monkeypatch.setattr(ep.subprocess, "run", fake_run)
    ep._restart()
    assert seen["neo-sessions"] >= _drain_default() + 60, seen
    assert seen["neo-web"] == ep.RESTART_TIMEOUT_SECS, seen
    audited = (tmp_path / "p.jsonl").read_text()
    assert audited.count('"restart_waited"') == 2, "every restart says how long the stop took"
