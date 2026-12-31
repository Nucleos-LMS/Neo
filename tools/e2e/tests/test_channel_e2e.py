"""Pytest entry for the channel e2e (tools/e2e/tests/channel_e2e.py).

Skipped unless NEO_E2E=1: it drives real Claude (about $1 and under a minute
per run), so it never rides along with the unit suites. It runs the harness as
a SUBPROCESS -- the harness rewrites process-wide state (env, sys.path, the
Graph/Slack/DNS seams) and that must not leak into a pytest session.

    NEO_E2E=1 $NEO_HOME/.venv/bin/python -m pytest tools/e2e/tests -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from neo.core import paths  # noqa: E402

HARNESS = Path(__file__).resolve().parent / "channel_e2e.py"
REPO = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.skipif(os.environ.get("NEO_E2E") != "1",
                                reason="real-Claude e2e; set NEO_E2E=1 to run")


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    out = tmp_path_factory.mktemp("e2e") / "report.json"
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_CURRENT_TEST", "PYTEST_ADDOPTS")}
    argv = [sys.executable, str(HARNESS), "--repo", str(REPO), "--json", str(out)]
    routes = os.environ.get("NEO_E2E_ROUTES_DB") or str(paths.state_db_path())
    if Path(routes).exists():
        argv += ["--routes-db", routes]
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=900)
    sys.stdout.write(proc.stdout[-4000:])
    assert out.exists(), f"harness wrote no report (rc={proc.returncode}): {proc.stderr[-2000:]}"
    data = json.loads(out.read_text())
    data["_rc"] = proc.returncode
    return data


def test_harness_could_run(report):
    assert not report.get("unavailable"), report.get("unavailable")


def test_no_network_escaped(report):
    assert report.get("net_violations") == [], report.get("net_violations")


@pytest.mark.parametrize("case", ["E1", "E2", "E3", "E4", "E5", "S1", "S2", "S3"])
def test_case(report, case):
    row = next((c for c in report["cases"] if c["name"] == case), None)
    assert row is not None, f"{case} missing from the report"
    assert row["status"] in ("PASS", "FLAKY"), f"{case}: {row['detail']}\n{json.dumps(row['evidence'])[:3000]}"
