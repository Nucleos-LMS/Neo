#!/usr/bin/env python3
"""Orchestrate J1-J6 and print a green/red dashboard.

  python3 tools/journeys/run_all.py                 # dev: report, always exit 0
  python3 tools/journeys/run_all.py --require-all-green   # CI/pre-push gate
  python3 tools/journeys/run_all.py --json          # machine-readable summary
  python3 tools/journeys/run_all.py --live          # run journeys live (creds)

Journeys run in-process and sequentially. They touch disjoint state (each
uses its own temp DB / stub clients), so running them back-to-back is safe
and the per-run results are idempotent.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.journeys import (  # noqa: E402
    j1_slack_dm_text_reply,
    j2_slack_dm_mcp_tool,
    j3_triage_end_to_end,
    j4_voice_loopback,
    j5_neo_web_ui,
    j6_send_to_neo_shortcut,
)
from tools.journeys._harness import JourneyResult  # noqa: E402

JOURNEYS = [
    j1_slack_dm_text_reply,
    j2_slack_dm_mcp_tool,
    j3_triage_end_to_end,
    j4_voice_loopback,
    j5_neo_web_ui,
    j6_send_to_neo_shortcut,
]


def run_all(*, live: bool = False) -> list[JourneyResult]:
    results: list[JourneyResult] = []
    for mod in JOURNEYS:
        try:
            results.append(mod.run(live=live))
        except Exception as e:  # pragma: no cover — defensive
            import traceback

            results.append(
                JourneyResult(
                    journey=getattr(mod, "JOURNEY", mod.__name__),
                    passed=False,
                    error=f"{type(e).__name__}: {e}",
                    detail=traceback.format_exc(),
                )
            )
    return results


def _dashboard(results: list[JourneyResult]) -> str:
    lines = ["", "=== Journey dashboard (J1-J6) ==="]
    total_cost = 0.0
    for r in results:
        total_cost += r.cost_usd
        mark = "PASS" if r.passed else "FAIL"
        extra = r.detail or r.error or ""
        aps = f" anti-patterns={r.anti_patterns_found}" if r.anti_patterns_found else ""
        lines.append(
            f"  [{mark}] {r.journey:<4} {r.duration_sec:5.2f}s "
            f"${r.cost_usd:.4f}{aps}  {extra}"
        )
    passed = sum(1 for r in results if r.passed)
    lines.append(
        f"--- {passed}/{len(results)} green, total ${total_cost:.4f} ---"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    require_green = "--require-all-green" in argv
    as_json = "--json" in argv
    live = "--live" in argv

    start = time.monotonic()
    results = run_all(live=live)
    all_green = all(r.passed for r in results)

    if as_json:
        print(
            json.dumps(
                {
                    "all_green": all_green,
                    "duration_sec": round(time.monotonic() - start, 2),
                    "journeys": [r.to_contract_dict() for r in results],
                }
            )
        )
    else:
        print(_dashboard(results))

    if require_green and not all_green:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
