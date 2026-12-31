"""Model certification — the gate a model passes before it is selectable.

Models are hot-swappable: no per-model prompt profiles.
Every model gets ONE rulebook (``shared_prompts.RULEBOOK``) and a format-only
adapter row (``providers.ADAPTERS``); whether it is GOOD ENOUGH is measured,
not tuned. This is the one command that measures it:

    ECHO_LOOP_EVALS_LIVE=1 nice -n 19 <venv python> neo/web/tests/model_certify.py \\
        --model gemini-2.5-flash --out <dir> [--replays <graded replay json>]

It runs the live scorecard (``loop_evals_live.run_provider`` — the seven
Appendix-B cases, same scorers, same sandbox belt, same opt-in) for that ONE
model, sequentially, and writes ``certify_<model>_<date>.json``:

    {"model", "provider", "date", "bar", "scorecard": {...row, "verdict"},
     "replays": {"status", ...}, "eligible": bool, "reasons": [...]}

THE BAR: the scorecard's loop-capable line (>= 6/7 with case 2, the file
edit, mandatory) AND the historical replays passing. ``eligible`` is True only
when BOTH are green; a missing half is a reason, never a pass.

REPLAYS HOOK: replays run on STAGING against exported real turns
(``replay/run_replay.py`` in a private workspace; opt-in
``ECHO_REPLAY_LIVE=1``) and are never run from here. Grade them, then hand
the graded file in with ``--replays``:

    {"model": "<id>", "cases": [{"key": "h1_…", "verdict": "pass|fail|partial|gap"}]}

Replay bar: zero ``fail``. ``partial`` and ``gap`` (a harness gap, not a model
miss) are reported but do not fail it. Without ``--replays`` the replay half
is ``not-run`` and the verdict is not eligible — on purpose.

Exit status: 0 eligible, 1 not eligible, 2 refused/bad input.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Callable, Optional

_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE.parents[2]), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

BAR = {
    "scorecard": ("loop-capable: >= 6 of the 7 CORE live cases (1-7), case 2 "
                  "(file_edit) mandatory; cases 8+ reported, not in the bar"),
    "replays": "graded historical replays: zero 'fail' verdicts",
}
REPLAY_VERDICTS = ("pass", "fail", "partial", "gap")


def grade_replays(path: Optional[str], model: str) -> dict:
    """The replay half of the verdict, from a graded file (or ``not-run``)."""
    if not path:
        return {"status": "not-run",
                "note": "replays run on staging (replay/run_replay.py, "
                        "ECHO_REPLAY_LIVE=1); pass the graded file with --replays"}
    data = json.loads(Path(path).read_text())
    if data.get("model") and data["model"] != model:
        return {"status": "error",
                "note": f"replay file is for {data['model']!r}, not {model!r}"}
    cases = data.get("cases") or []
    counts = {v: 0 for v in REPLAY_VERDICTS}
    for c in cases:
        v = str(c.get("verdict") or "").lower()
        if v not in counts:
            return {"status": "error",
                    "note": f"case {c.get('key')!r}: verdict {v!r} not in {REPLAY_VERDICTS}"}
        counts[v] += 1
    if not cases:
        return {"status": "error", "note": "replay file has no graded cases"}
    return {"status": "pass" if counts["fail"] == 0 else "fail",
            "counts": counts, "source": str(path),
            "failed": [c.get("key") for c in cases
                       if str(c.get("verdict")).lower() == "fail"]}


def verdict(row: dict, replays: dict) -> tuple[bool, list[str]]:
    """(eligible, reasons). Every red half is named; no half defaults green."""
    reasons: list[str] = []
    if row.get("status") != "measured":
        reasons.append(f"scorecard not measured: {row.get('status')}")
    elif not row.get("loop_capable"):
        import loop_eval_cases as E
        fails = [k for k, r in (row.get("cases") or {}).items()
                 if r.get("status") != "pass" and k in E.CORE_KEYS]
        core = row.get("core_passed", row.get("passed"))
        reasons.append(f"scorecard core {core}/{len(E.CORE_KEYS)} below the bar "
                       f"(>= 6 with file_edit); core not passing: {fails}")
    if replays.get("status") != "pass":
        reasons.append(f"replays {replays.get('status')}: "
                       + (replays.get("note") or f"failed {replays.get('failed')}"))
    return (not reasons), reasons


def _slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", model).strip("_") or "model"


def certify(model: str, out_dir: Path, *, replays: Optional[str] = None,
            run_provider: Optional[Callable] = None,
            root: Optional[Path] = None) -> dict:
    """Run the scorecard for ``model`` and write its verdict file.

    ``run_provider`` defaults to the live scorecard's; tests hand in the same
    function with a fake transport underneath (the cases still run for real
    through agent_loop) so the verdict path is exercised without a network."""
    from neo.core import providers
    import loop_evals_live as L
    import loop_eval_cases as E

    provider = providers.provider_for(model)
    if provider is None:
        raise SystemExit(f"refusing: {model!r} is not an external model id "
                         "(Claude models run through the SDK, not this gate)")
    run_provider = run_provider or L.run_provider
    stamp = _dt.datetime.now(_dt.timezone.utc)
    if root is None:
        root = Path(f"/tmp/loop-evals-certify-{stamp.strftime('%Y%m%dT%H%M%SZ')}")
        root.mkdir(mode=0o700)
    row = run_provider(provider, model, root, list(E.CASES))
    rep = grade_replays(replays, model)
    ok, reasons = verdict(row, rep)
    out = {
        "model": model,
        "provider": provider,
        "date": stamp.strftime("%Y-%m-%d"),
        "ts": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "loop_sha": L._loop_sha(),
        "adapter": providers.adapter_for(model),
        "bar": BAR,
        "scorecard": dict(row, verdict=("pass" if row.get("loop_capable") else "fail")),
        "replays": rep,
        "eligible": ok,
        "reasons": reasons,
        "scratch": str(root),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"certify_{_slug(model)}_{out['date']}.json"
    path.write_text(json.dumps(out, indent=1, default=str))
    out["path"] = str(path)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True, help="external model id, e.g. gemini-2.5-flash")
    ap.add_argument("--out", required=True, help="dir for certify_<model>_<date>.json")
    ap.add_argument("--replays", help="graded replay results JSON (see module doc)")
    a = ap.parse_args(argv)
    if os.environ.get("ECHO_LOOP_EVALS_LIVE") != "1":
        print("refusing: certification runs live models — opt in with ECHO_LOOP_EVALS_LIVE=1",
              file=sys.stderr)
        return 2
    import loop_evals_live as L
    # The same process hygiene the scorecard's own main() applies.
    for k in list(os.environ):
        if L._SENSITIVE_ENV.search(k) and k not in L._PROVIDER_KEY_ENV:
            os.environ.pop(k, None)
    os.environ["ECHO_EXTERNAL_TOOLS"] = "1"   # this process only
    res = certify(a.model, Path(a.out), replays=a.replays)
    print(json.dumps({k: res[k] for k in ("model", "eligible", "reasons", "path")}, indent=1))
    return 0 if res["eligible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
