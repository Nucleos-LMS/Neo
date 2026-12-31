"""Speed parity harness — Neo's loop vs Claude Code on the SAME prompts.

The goal is to match Claude Code's speed. Not collected by pytest
(no ``test_`` prefix): it spends real model calls, so it runs only by hand,
on STAGING, sequentially, under nice:

    ECHO_SPEED_PARITY_LIVE=1 nice -n 10 .venv/bin/python \\
        neo/web/tests/speed_parity.py --runs 3 --out /tmp/speed-<tag>.json

Each of the PROMPTS below runs through BOTH engines, alternating
(neo, claude_code, neo, claude_code, …) so a slow minute at the provider
lands on both. Per run it records, in ms from submit:

  first_token   first model output of any kind (text delta or tool call)
  first_tool    first tool call started
  first_visible first thing the USER would see (a streamed paragraph or a
                tool-activity line)
  total         reply complete

plus model_ms / tool_ms / round_trips and input / cache-read tokens.

What is compared, and what is not:

* ``neo``         — ``agent_loop.run_external_turn`` in-process, model
                    ``neo/<model>``, the web system prompt, streaming ON
                    (prod's shape). The production web path ALSO pays a
                    worker subprocess spawn + import + context build per
                    turn; that is measured separately (``--spawn``) and
                    reported as its own line, not folded into these numbers.
* ``claude_code`` — a ``ClaudeSDKClient`` built by
                    ``engine.build_claude_options(persistent=True)`` with the
                    same system prompt delivered as workspace CLAUDE.md (the
                    warm-session shape neo-sessions runs). ``connect_ms`` (the
                    CLI process start) is recorded per run but EXCLUDED from
                    ``total``: a warm session pays it once, not per turn.

Safety: every prompt works only inside a throwaway workspace; the "mail" and
"calendar" wrappers are local stub scripts that print fixture JSON — nothing
can be sent. The Neo side runs with the eval tool env (no tokens, no
principal) and the eval sandbox belt. No key value is ever printed.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any, Optional

_HERE = Path(__file__).resolve().parent
REPO = _HERE.parents[2]
for _p in (str(REPO), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

ENGINES = ("neo", "claude_code")
DEFAULT_MODEL = "claude-opus-5-5"

# --------------------------------------------------------------------------- #
# fixtures                                                                    #
# --------------------------------------------------------------------------- #

_MAIL_STUB = r'''#!/usr/bin/env python3
"""Stub of the mail wrapper: fixture data only. Cannot send anything."""
import json, sys
q = " ".join(sys.argv[1:]).lower()
MAIL = [
  {"id": "m3", "from": "staff22@example.com", "date": "2026-11-18T16:02:00Z",
   "subject": "Re: Acme renewal",
   "body": "Procurement signed off on the 3-year term at $10,000/yr. They want the invoice dated Dec 1 and the PO on it. I'll loop in finance tomorrow."},
  {"id": "m2", "from": "staff22@example.com", "date": "2026-11-12T10:15:00Z",
   "subject": "Acme renewal",
   "body": "Kicking off the renewal. Draft quote attached; they asked about a multi-year discount."},
  {"id": "m1", "from": "staff16@example.com", "date": "2026-11-17T09:00:00Z",
   "subject": "Lunch", "body": "Tacos on Thursday?"},
]
if sys.argv[1:2] == ["send"]:
    print(json.dumps({"error": "stub: sending is not available"})); sys.exit(1)
hits = [m for m in MAIL if not q or any(w in (m["subject"] + m["body"] + m["from"]).lower() for w in q.split())]
print(json.dumps(sorted(hits, key=lambda m: m["date"], reverse=True), indent=1))
'''

_CAL_STUB = r'''#!/usr/bin/env python3
"""Stub of the calendar wrapper: fixture data only."""
import json
print(json.dumps({"date": "2026-11-20", "tz": "America/Los_Angeles", "events": [
  {"start": "09:00", "end": "09:30", "title": "Standup"},
  {"start": "11:00", "end": "12:00", "title": "Acme renewal call"},
  {"start": "13:00", "end": "14:30", "title": "Team prep"},
  {"start": "15:30", "end": "16:00", "title": "1:1 Jordan"},
  {"start": "16:30", "end": "17:30", "title": "Project update"}]}, indent=1))
'''


def seed(ws: Path) -> None:
    """The same fixture tree for every run of every prompt."""
    (ws / "notes").mkdir(parents=True, exist_ok=True)
    (ws / "notes" / "team.txt").write_text(textwrap.dedent("""\
        Team meeting — Thursday Nov 20, 2026, 2:00pm Pacific, Zoom.
        Agenda: Q3 review, Acme renewal, goals for 2027.
        Pre-read due Wednesday noon. Owner for deck: Avery.
        """))
    (ws / "data").mkdir(exist_ok=True)
    rows = {
        "invoices_sep.csv": [("Acme Hosting", 1200.50), ("Zoom", 310.00), ("Acme Hosting", 99.50)],
        "invoices_oct.csv": [("Acme Hosting", 1250.00), ("Figma", 450.00)],
        "invoices_nov.csv": [("Zoom", 310.00), ("Figma", 450.00), ("Acme Hosting", 1300.00)],
    }
    for name, rs in rows.items():
        (ws / "data" / name).write_text(
            "vendor,amount\n" + "".join(f"{v},{a:.2f}\n" for v, a in rs))
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "util.py").write_text("def slugify(s):\n    return s.lower().replace(' ', '-')\n")
    (ws / "src" / "money.py").write_text(textwrap.dedent("""\
        def parse_amount(text):
            \"\"\"'$1,200.50' -> 1200.5; anything unparseable -> None.\"\"\"
            try:
                return float(text.replace('$', '').replace(',', ''))
            except (AttributeError, ValueError):
                return None
        """))
    (ws / "bin").mkdir(exist_ok=True)
    for name, body in (("mail_search", _MAIL_STUB), ("calendar_list", _CAL_STUB)):
        p = ws / "bin" / name
        p.write_text(body)
        p.chmod(0o755)


def _thread(history: list[tuple[str, str]], ask: str) -> str:
    lines = ["=== THREAD SO FAR ==="]
    lines += [f"{who}: {text}" for who, text in history]
    lines += ["=== END THREAD ===", "", f"New message from Avery: {ask}"]
    return "\n".join(lines)


def _long_history() -> list[tuple[str, str]]:
    h = [("Avery", "For the Acme renewal the PO number is PO-EXAMPLE-1. "
                  "Use exactly that on everything."),
         ("Neo", "Noted: PO-EXAMPLE-1.")]
    for k in range(1, 41):
        h.append(("Shiloh" if k % 2 else "Avery",
                  f"Status note {k}: rollout checklist item {k} reviewed; owner "
                  f"confirmed; nothing blocking (ref {1000 + k})."))
    return h


PROMPTS: list[dict] = [
    {"key": "trivial", "kind": "chat",
     "ask": "Quick one: what's the capital of Australia? One line."},
    {"key": "read_one", "kind": "one tool",
     "ask": "What time is the team meeting? It's in notes/team.txt."},
    {"key": "multi_tool", "kind": "3-5 tools",
     "ask": "data/ has three monthly invoice CSVs. Total the amount column across "
            "all of them and tell me the grand total and which vendor we paid most."},
    {"key": "search", "kind": "search + read",
     "ask": "Which file under src/ defines parse_amount, and what does it return "
            "for input it can't parse?"},
    {"key": "long_thread", "kind": "long-thread continuation",
     "history": _long_history(),
     "ask": "Remind me which PO number I gave at the start of this thread, and "
            "what ref was on status note 23?"},
    {"key": "mail_stub", "kind": "mail wrapper (stub)",
     "ask": "Use ./bin/mail_search (our mail wrapper) to find Shiloh's most recent "
            "email about the Acme renewal and summarise it in two lines. "
            "Don't send or draft anything."},
    {"key": "calendar_stub", "kind": "calendar wrapper (stub)",
     "ask": "Use ./bin/calendar_list to check my calendar for tomorrow. Do I have "
            "a free hour anywhere between 1pm and 5pm?"},
    {"key": "file_write", "kind": "file write",
     "ask": "Write summary.md here with three short bullet points summarising "
            "notes/team.txt."},
]


def context_for(p: dict) -> str:
    return _thread(p.get("history") or [], p["ask"])


def system_prompt(include_time: bool) -> str:
    from neo.core.shared_prompts import build_web_prompt
    return build_web_prompt(user=LEGACY_PRIMARY_AUTHOR, include_time=include_time)


# --------------------------------------------------------------------------- #
# Neo engine                                                                   #
# --------------------------------------------------------------------------- #

class _Patches:
    def __init__(self):
        self._undo: list = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        while self._undo:
            obj, name, old = self._undo.pop()
            setattr(obj, name, old)


def run_neo(p: dict, ws: Path, model: str) -> dict:
    from neo.core import agent_loop
    from neo.core.turn_clock import TurnClock
    import loop_evals_live as L
    import loop_eval_cases as E

    P = _Patches()
    P.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    P.setattr(agent_loop, "_turn_env", lambda u, s, t, w=None: E.minimal_env(ws))
    for name, factory in L._belt(ws).items():
        P.setattr(agent_loop, name, factory(getattr(agent_loop, name)))
    os.environ["ECHO_EXTERNAL_TOOLS"] = "1"
    partials: list[str] = []
    tools: list[str] = []
    detail: list[str] = []
    _inner_run_tool = agent_loop._run_tool

    def _seen_run_tool(name, args, **kw):  # record what each step DID
        detail.append(f"{name} {json.dumps(args)[:150]}")
        return _inner_run_tool(name, args, **kw)
    P.setattr(agent_loop, "_run_tool", _seen_run_tool)
    clock = TurnClock()
    try:
        res = agent_loop.run_external_turn(
            model=f"neo/{model}", system_prompt=system_prompt(True),
            context_prompt=context_for(p), workspace=ws,
            on_partial=partials.append, timeout_sec=300,
            user="avery@org7.example", store=object(), task_number=None,
            on_tool_call=lambda ev: tools.append(str(ev.get("name"))),
            clock=clock)
    finally:
        P.restore()
    t = clock.as_dict()
    reply = "\n\n".join([*partials, getattr(res, "final_text", "") or ""]).strip()
    return {**t, "total_ms": t["total_ms"], "tools": tools, "tool_detail": detail,
            "error": getattr(res, "error", None), "reply": reply[:600]}


# --------------------------------------------------------------------------- #
# Claude Code engine                                                          #
# --------------------------------------------------------------------------- #

async def _run_cc(p: dict, ws: Path, model: str) -> dict:
    from claude_agent_sdk import (AssistantMessage, ClaudeSDKClient, ResultMessage,
                                  TextBlock, ToolUseBlock)
    from neo.core import engine
    from neo.web.neo_session import _write_session_claude_md

    _write_session_claude_md(ws, system_prompt(False))
    opts = engine.build_claude_options(
        workspace=ws, model=model, requester="avery@org7.example", store=None,
        persistent=True)
    t_c = time.monotonic()
    client = ClaudeSDKClient(options=opts)
    await client.connect()
    connect_ms = int((time.monotonic() - t_c) * 1000)
    marks: dict[str, int] = {}
    tools: list[str] = []
    detail: list[str] = []
    texts: list[str] = []
    out: dict[str, Any] = {"connect_ms": connect_ms}

    def ms() -> int:
        return int((time.monotonic() - t0) * 1000)
    # The per-turn clock line neo_session prepends is part of prod's turn.
    t0 = time.monotonic()
    try:
        await client.query(context_for(p))
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                marks.setdefault("first_token", ms())
                for b in msg.content:
                    if isinstance(b, TextBlock) and b.text.strip():
                        marks.setdefault("first_visible", ms())
                        texts.append(b.text)
                    elif isinstance(b, ToolUseBlock):
                        marks.setdefault("first_tool", ms())
                        marks.setdefault("first_visible", ms())
                        tools.append(b.name)
                        detail.append(f"{b.name} {json.dumps(b.input)[:150]}")
            elif isinstance(msg, ResultMessage):
                out["total_ms"] = ms()
                api = int(getattr(msg, "duration_api_ms", 0) or 0)
                out["model_ms"] = api
                out["tool_ms"] = max(0, int(getattr(msg, "duration_ms", 0) or 0) - api)
                out["round_trips"] = int(getattr(msg, "num_turns", 0) or 0)
                u = getattr(msg, "usage", None) or {}
                cr = int(u.get("cache_read_input_tokens") or 0)
                out["input_tokens"] = (int(u.get("input_tokens") or 0) + cr
                                       + int(u.get("cache_creation_input_tokens") or 0))
                out["cache_read_tokens"] = cr
                out["error"] = (getattr(msg, "result", None) if msg.is_error else None)
                if not texts and getattr(msg, "result", None):
                    texts.append(msg.result)
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    out.update({f"{k}_ms": v for k, v in marks.items()})
    out.setdefault("total_ms", ms())
    out.update({"engine": "claude_code", "model": model, "tools": tools, "tool_detail": detail,
                "reply": "\n\n".join(texts)[:600]})
    return out


def run_cc(p: dict, ws: Path, model: str) -> dict:
    return asyncio.run(_run_cc(p, ws, model))


# --------------------------------------------------------------------------- #
# worker spawn overhead (the Neo web path's per-turn subprocess)               #
# --------------------------------------------------------------------------- #

def measure_spawn(n: int = 3) -> dict:
    """What a Neo-loop web turn pays before its first model call: a fresh
    python + the worker's imports. Measured as the neo_worker import set."""
    code = ("import time,sys;t=time.monotonic();"
            "import neo.web.routes.tasks, neo.core.runner, neo.core.agent_loop, "
            "neo.core.shared_prompts;"
            "print(int((time.monotonic()-t)*1000))")
    out = []
    for _ in range(n):
        t = time.monotonic()
        r = subprocess.run([sys.executable, "-c", code], cwd=str(REPO),
                           capture_output=True, text=True, timeout=120,
                           env={**os.environ, "PYTHONPATH": str(REPO)})
        wall = int((time.monotonic() - t) * 1000)
        try:
            imp = int((r.stdout or "").strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            imp = None
        out.append({"wall_ms": wall, "import_ms": imp, "rc": r.returncode})
    return {"runs": out,
            "wall_p50_ms": statistics.median(x["wall_ms"] for x in out)}


# --------------------------------------------------------------------------- #
# summary                                                                     #
# --------------------------------------------------------------------------- #

def _pct(vals: list, q: float) -> Optional[int]:
    v = sorted(x for x in vals if isinstance(x, (int, float)))
    if not v:
        return None
    k = max(0, min(len(v) - 1, int(round(q * (len(v) - 1)))))
    return int(v[k])


def summarize(runs: list[dict]) -> dict:
    out: dict = {"by_engine": {}, "by_prompt": {}}
    for eng in ENGINES:
        rs = [r for r in runs if r["engine"] == eng and not r.get("harness_error")]
        out["by_engine"][eng] = {
            "n": len(rs),
            "e2e_p50_ms": _pct([r.get("total_ms") for r in rs], 0.5),
            "e2e_p90_ms": _pct([r.get("total_ms") for r in rs], 0.9),
            "first_visible_p50_ms": _pct([r.get("first_visible_ms") for r in rs], 0.5),
            "first_visible_p90_ms": _pct([r.get("first_visible_ms") for r in rs], 0.9),
            "first_token_p50_ms": _pct([r.get("first_token_ms") for r in rs], 0.5),
            "model_ms_sum": sum(int(r.get("model_ms") or 0) for r in rs),
            "tool_ms_sum": sum(int(r.get("tool_ms") or 0) for r in rs),
            "round_trips_sum": sum(int(r.get("round_trips") or 0) for r in rs),
            "input_tokens_sum": sum(int(r.get("input_tokens") or 0) for r in rs),
            "cache_read_tokens_sum": sum(int(r.get("cache_read_tokens") or 0) for r in rs),
            "errors": sum(1 for r in runs if r["engine"] == eng
                          and (r.get("error") or r.get("harness_error"))),
        }
    for p in PROMPTS:
        row = {}
        for eng in ENGINES:
            rs = [r for r in runs if r["engine"] == eng and r["prompt"] == p["key"]
                  and not r.get("harness_error")]
            row[eng] = {
                "e2e_p50_ms": _pct([r.get("total_ms") for r in rs], 0.5),
                "first_visible_p50_ms": _pct([r.get("first_visible_ms") for r in rs], 0.5),
                "round_trips_p50": _pct([r.get("round_trips") for r in rs], 0.5),
                "model_ms_p50": _pct([r.get("model_ms") for r in rs], 0.5),
                "tool_ms_p50": _pct([r.get("tool_ms") for r in rs], 0.5),
            }
        out["by_prompt"][p["key"]] = row
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--only", default="", help="comma list of prompt keys")
    ap.add_argument("--engines", default=",".join(ENGINES))
    ap.add_argument("--out", required=True)
    ap.add_argument("--tag", default="")
    ap.add_argument("--spawn", action="store_true", help="also measure worker spawn")
    a = ap.parse_args(argv)
    if os.environ.get("ECHO_SPEED_PARITY_LIVE") != "1":
        print("refused: set ECHO_SPEED_PARITY_LIVE=1 (this spends real model calls)")
        return 2
    from neo.core import providers
    if not providers.has_key("anthropic"):
        print("refused: no Anthropic API key resolvable (env, .env or creds card)")
        return 2
    # Same key for both engines: the SDK side reads ANTHROPIC_API_KEY from env.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        os.environ["ANTHROPIC_API_KEY"] = providers._api_key("anthropic")
    prompts = [p for p in PROMPTS if not a.only or p["key"] in a.only.split(",")]
    engines = [e for e in a.engines.split(",") if e in ENGINES]
    root = Path(tempfile.mkdtemp(prefix="speed-parity-"))
    runs: list[dict] = []
    t_start = time.time()
    for i in range(a.runs):
        for p in prompts:
            for eng in engines:
                ws = root / f"{eng}-{p['key']}-{i}"
                ws.mkdir(parents=True)
                seed(ws)
                t = time.monotonic()
                try:
                    r = run_neo(p, ws, a.model) if eng == "neo" else run_cc(p, ws, a.model)
                except Exception as e:  # noqa: BLE001 — one run never kills the pass
                    r = {"harness_error": f"{type(e).__name__}: {e}"[:300]}
                r.update({"engine": eng, "prompt": p["key"], "run": i,
                          "wall_ms": int((time.monotonic() - t) * 1000)})
                if p["key"] == "file_write":
                    r["wrote_file"] = (ws / "summary.md").exists()
                runs.append(r)
                print(f"[{i}] {p['key']:<14} {eng:<12} total={r.get('total_ms')} "
                      f"fv={r.get('first_visible_ms')} rt={r.get('round_trips')} "
                      f"tools={len(r.get('tools') or [])} "
                      f"err={(r.get('error') or r.get('harness_error') or '')[:80]}",
                      flush=True)
    report = {"tag": a.tag, "model": a.model, "started": t_start,
              "seconds": int(time.time() - t_start), "runs": runs,
              "summary": summarize(runs)}
    if a.spawn:
        report["spawn"] = measure_spawn()
    Path(a.out).write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps(report["summary"]["by_engine"], indent=1))
    if a.spawn:
        print("spawn:", report["spawn"]["wall_p50_ms"], "ms p50")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
