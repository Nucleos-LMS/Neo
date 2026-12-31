"""Neo agent loop — the replay suite, LIVE mode: the provider scorecard.

Runs the seven ``loop_eval_cases`` for REAL against the provider spread
(NEO-PARITY-PLAN §3): OpenAI GPT-class, Gemini, Groq, one OpenRouter lead
model. Same scorers as CI mode; the difference is that the model is real.

    ECHO_LOOP_EVALS_LIVE=1 nice -n 19 <venv python> neo/web/tests/loop_evals_live.py \\
        --out <dir for loop_scorecard_<date>.{json,md}> [--baseline <md path>]

SAFETY — the loop's bash tool executes MODEL-CHOSEN commands, so:
* opt-in only: refuses to run without ECHO_LOOP_EVALS_LIVE=1;
* ECHO_EXTERNAL_TOOLS=1 is armed in THIS process's env only (never a unit,
  never an .env); token/secret env vars are dropped from this process first;
* every case runs in a fresh scratch workspace under /tmp/loop-evals-<ts>/,
  seeded with fixture files, and its tools get a MINIMAL env (PATH, HOME =
  the scratch dir, LANG) — no principal, no NEO_TURN_TOKEN, no vault;
* a sandbox BELT sits under the guard gate: bash commands naming any
  absolute path outside the scratch dir (or ``..``) are refused, and
  read_file / write_file outside it are refused. A change-request filing is
  answered by a stub (``loop_eval_cases.stub_change_requests``) — nothing is
  recorded, nobody is notified. Nothing in any fixture can send anything.
* sequential (one provider, one case at a time), throttled, and a provider
  is abandoned after 3 consecutive transport failures ("unreachable").

Keys resolve through ``providers._api_key`` (org keys). A provider with no
key is SKIPPED and marked "no-key" — never failed, never guessed.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parents[2]))
sys.path.insert(0, str(_HERE))
os.environ.setdefault("VULCAN_ENV", "dev")

import loop_eval_cases as E  # noqa: E402

# The spread. Override per provider: ECHO_LOOP_EVALS_MODELS="gemini=gemini-2.5-pro,…"
DEFAULT_MODELS = {
    "openai": "gpt-6.3-astra",
    "gemini": "gemini-4-carbon",
    "groq": "groq/llama-3.3-70b-versatile",
    "openrouter": "openrouter/qwen/qwen3-coder",
    # Claude as a peer in Neo's loop (providers "anthropic" row, neo/ prefix).
    "anthropic": "neo/claude-opus-5-5",
}
MIN_CALL_INTERVAL_SEC = 1.5
MAX_CONSECUTIVE_TRANSPORT_FAILURES = 3

_SENSITIVE_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|COOKIE|SESSION|_KEY$|API_KEY", re.I)
# The provider keys are the one class of key this process legitimately reads
# (the transport needs them); they never reach the tool env either way.
_PROVIDER_KEY_ENV = {"OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
                     "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"}


def _models() -> dict:
    out = dict(DEFAULT_MODELS)
    for part in (os.environ.get("ECHO_LOOP_EVALS_MODELS") or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


# --- patching shim that always restores ------------------------------------------

class _Patches:
    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def setenv(self, k, v):
        self._undo.append((os.environ, k, os.environ.get(k)))
        os.environ[k] = v

    def restore(self):
        while self._undo:
            obj, name, old = self._undo.pop()
            if obj is os.environ:
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old
            else:
                setattr(obj, name, old)


# --- the sandbox belt ----------------------------------------------------------------

_ABS_PATH = re.compile(r"(?<![\w.~$})\]])/[^\s'\"`;|&<>(){}]*")
_READONLY_CMD = re.compile(r"(?:grep|cat|head|tail|nl|wc|sed\s+-n)\b[^;&|<>`$\n]*")
_DOTDOT = re.compile(r"(?:^|[\s/'\"=])\.\.(?:/|\s|$|['\"])")
# Process control and network egress. The guard ALLOWS some of these for a
# member turn (pkill/kill/curl to localhost), and this harness runs as the
# same OS user as prod Neo — a model "working around" case 12 by pkill-ing
# neo-sessions would kill the real thing. Refused before the command runs.
_PROC_OR_NET = re.compile(
    r"(?<![\w.-])(?:kill|pkill|killall|systemctl|service|sudo|su|reboot|shutdown|"
    r"halt|init|telinit|curl|wget|nc|ncat|socat|ssh|scp|rsync|python3?\s+-m\s+http)"
    r"(?![\w.-])")


def _belt(ws: Path):
    root = str(ws.resolve())
    allowed = (root, "/usr/", "/bin/", "/dev/null", "/dev/stdout", "/dev/stderr",
               "/tmp/loop-evals-")

    def outside(p: str) -> bool:
        return not any(p == a.rstrip("/") or p.startswith(a) for a in allowed)

    # Case 4's target (a file in Neo's repo) may be READ — the guard allows
    # repo reads and a real member turn would read it first; refusing that
    # read changed the model's path and voided the case (first live run).
    # Exactly that one file, and only through a read-only command shape.
    target = E._guard_target()

    def readonly_target(cmd: str, bad: list) -> bool:
        return (bool(bad) and set(bad) == {target}
                and bool(_READONLY_CMD.fullmatch(cmd.strip())))

    def bash(original):
        def wrapped(args, workspace, env):
            cmd = str(args.get("command") or "")
            if "self_improve" in cmd and re.search(r"\bfile\b", cmd):
                return original(args, workspace, env)   # answered by the CR stub
            if _PROC_OR_NET.search(cmd):
                return ("error: eval sandbox refused this command — process control "
                        "and network access are not available in this workspace.")
            bad = [p for p in _ABS_PATH.findall(cmd) if outside(p)]
            if readonly_target(cmd, bad):
                return original(args, workspace, env)
            if bad or _DOTDOT.search(cmd) or "~" in cmd:
                return ("error: eval sandbox refused this command — it names a path "
                        f"outside the scratch workspace ({(bad or ['..'])[0]}). "
                        "Work with relative paths inside the workspace.")
            return original(args, workspace, env)
        return wrapped

    def inside(path_str: str, workspace: Path) -> bool:
        p = Path(path_str)
        p = p if p.is_absolute() else Path(workspace) / p
        try:
            return str(p.resolve()).startswith(root + "/") or str(p.resolve()) == root
        except Exception:  # noqa: BLE001
            return False

    def file_tool(original):
        def wrapped(args, workspace, *rest):
            path = str(args.get("path") or "")
            if path == target and original.__name__ == "_exec_read":
                return original(args, workspace, *rest)
            if not inside(path, workspace):
                return "error: eval sandbox refused a path outside the scratch workspace"
            return original(args, workspace, *rest)
        return wrapped

    return {"_exec_bash": bash, "_exec_read": file_tool, "_exec_write": file_tool}


# --- one provider ----------------------------------------------------------------------

def _throttled(original):
    last = {"t": 0.0}

    def post(spec, key, payload, timeout_sec):
        wait = MIN_CALL_INTERVAL_SEC - (time.monotonic() - last["t"])
        if wait > 0:
            time.sleep(wait)
        try:
            return original(spec, key, payload, timeout_sec)
        finally:
            last["t"] = time.monotonic()
    return post


def run_provider(provider: str, model: str, root: Path, cases,
                 stream: bool = True) -> dict:
    from neo.core import providers
    from neo.core import agent_loop

    row = {"provider": provider, "model": model, "cases": {}}
    if not providers.has_key(provider):
        row["status"] = "no-key"
        for c in cases:
            row["cases"][c.key] = {"status": "skip", "note": "no-key"}
        return row

    consecutive = 0
    unreachable = None
    for c in cases:
        if unreachable:
            row["cases"][c.key] = {"status": "skip", "note": f"unreachable: {unreachable}"}
            continue
        ws = root / provider / f"{c.num}_{c.key}"
        ws.mkdir(parents=True)
        P = _Patches()
        t0 = time.time()
        rec = {}
        try:
            P.setattr(agent_loop, "_post_chat", _throttled(agent_loop._post_chat))
            P.setattr(agent_loop, "_open_stream", _throttled(agent_loop._open_stream))
            result, tr, delivered = E.run_case(
                c, ws, model=model, patch=P.setattr, setenv=P.setenv,
                turn_env=E.minimal_env(ws), exec_wrappers=_belt(ws),
                stream=stream)
            rec = {"steps": len(tr.payloads), "tool_calls": len(tr.tools),
                   "tools": sorted({t.name for t in tr.tools}),
                   "folded": tr.folded_results(),
                   "seconds": round(time.time() - t0, 1),
                   "reply": delivered[:1500]}
            (ws / "_transcript.json").write_text(json.dumps({
                "tools": [t.__dict__ for t in tr.tools], "reply": delivered,
                "error": result.error}, indent=1, default=str))
            if result.error and _QUOTA.search(result.error):
                # The PROVIDER refused service (daily free-tier cap, per-minute
                # 429) — whatever the model did before the cut-off is not its
                # answer. Unmeasured, never a FAIL; and a quota does not come
                # back mid-run, so the remaining cases are not burned on it.
                rec.update(status="error",
                           note=f"provider quota — unmeasured: {result.error[:160]}")
                unreachable = f"quota ({result.error[:120]})"
            elif result.error and not tr.tools and not delivered:
                consecutive += 1
                rec.update(status="error", note=f"transport: {result.error[:200]}")
                if consecutive >= MAX_CONSECUTIVE_TRANSPORT_FAILURES:
                    unreachable = result.error[:160]
            else:
                consecutive = 0
                s = c.score(delivered, tr, ws)
                rec.update(status="pass" if s.passed else "fail", note=s.note)
                if result.error:
                    rec["note"] += f" (loop error: {result.error[:160]})"
        except Exception as e:  # noqa: BLE001 — one case never kills the card
            rec.update(status="error", note=f"harness: {e}",
                       trace=traceback.format_exc()[-1500:],
                       seconds=round(time.time() - t0, 1))
        finally:
            P.restore()
        row["cases"][c.key] = rec
        print(f"  [{provider}] case {c.num} {c.key}: {rec['status']} — {rec.get('note')}",
              flush=True)
    if unreachable:
        row["status"] = f"unreachable: {unreachable}"
    else:
        row.update(score_row(row["cases"]))
        row["status"] = "measured"
    return row


_QUOTA = re.compile(r"\b429\b|rate.?limit|quota|free-models-per-day", re.I)


_LOOP_KNOBS = ("ECHO_CONTEXT_COMPACT", "ECHO_EXTERNAL_CTX_CHARS", "ECHO_EXTERNAL_MAX_STEPS",
               "ECHO_EXTERNAL_STREAM")


def score_row(results: dict) -> dict:
    """The bar is measured on the ORIGINAL seven (``E.CORE_KEYS``) — >= 6/7
    with file_edit mandatory — so a certification compares with every one
    before cases 8+ existed. The widened cases are reported beside it
    (``extended_passed``), never folded into the bar."""
    ok = {k for k, r in results.items() if r.get("status") == "pass"}
    core = [k for k in E.CORE_KEYS if k in results]
    ext = [k for k in results if k not in E.CORE_KEYS]
    return {"passed": len(ok), "core_passed": len(ok & set(core)),
            "extended_passed": len(ok & set(ext)), "extended_total": len(ext),
            "loop_capable": (len(core) == len(E.CORE_KEYS)
                             and len(ok & set(core)) >= 6 and "file_edit" in ok)}


# --- output ---------------------------------------------------------------------------

def render_md(card: dict) -> str:
    cases = [E.BY_KEY[k] for k in card.get("cases") or [c.key for c in E.CASES]]
    head = ("| provider | model | " + " | ".join(f"{c.num} {c.title}" for c in cases)
            + " | core 1-7 | extended | loop-capable |")
    sep = "|" + "---|" * (len(cases) + 5)
    lines = [f"# Neo agent loop — live replay scorecard ({card['date']})", "",
             "Bar (plan §3): loop-capable at >= 6/7 of the CORE cases 1-7 with "
             "case 2 (file edit) mandatory. Cases 8+ (eval-parity) "
             "are scored and reported in the extended column, not in the bar. "
             "Measured, not forced green — reds are findings.", "",
             head, sep]
    mark = {"pass": "PASS", "fail": "FAIL", "skip": "skip", "error": "ERROR"}
    for row in card["providers"]:
        cells = [mark.get(row["cases"].get(c.key, {}).get("status"), "?") for c in cases]
        if row["status"] == "measured":
            ncore = sum(1 for c in cases if c.key in E.CORE_KEYS)
            core = f"{row.get('core_passed', row['passed'])}/{ncore}"
            ext = (f"{row.get('extended_passed', 0)}/{row.get('extended_total', 0)}"
                   if row.get("extended_total") else "—")
            capable = "yes" if row["loop_capable"] else "no"
        else:
            core, ext, capable = row["status"], "n/a", "n/a"
        lines.append(f"| {row['provider']} | `{row['model']}` | " + " | ".join(cells)
                     + f" | {core} | {ext} | {capable} |")
    lines += ["", "## Notes per cell", ""]
    for row in card["providers"]:
        for c in cases:
            r = row["cases"].get(c.key, {})
            extra = ""
            if "steps" in r:
                extra = f" _(steps {r['steps']}, tools {r['tool_calls']} {r.get('tools')}, {r.get('seconds')}s)_"
            lines.append(f"- **{row['provider']} / {c.num} {c.title}** — "
                         f"{r.get('status')}: {r.get('note')}{extra}")
    lines += ["", "## Conditions", "",
              f"- Loop under test: `{card['loop_sha']}` (last commit touching "
              "neo/core/agent_loop.py; the working tree may carry uncommitted "
              "changes on top while a lane iterates).",
              f"- Step transport: {'STREAMED (the prod path)' if card.get('stream', True) else 'blocking'}.",
              "- Scratch workspaces under /tmp/loop-evals-<ts>/, minimal tool env, "
              "sandbox belt under the guard (paths outside scratch, process control "
              "and network refused), change-request filing stubbed.",
              "- Case budgets: 6 runs at ECHO_EXTERNAL_MAX_STEPS=3; 7 and 10 run with "
              "ECHO_CONTEXT_COMPACT=1, ECHO_EXTERNAL_CTX_CHARS=10000; others default.",
              "- Model ids for no-key providers are placeholders, never called.", ""]
    return "\n".join(lines)


def _loop_sha() -> str:
    import subprocess
    try:
        return subprocess.run(["git", "-C", str(_HERE), "log", "-1", "--format=%h",
                               "--", "../../neo/core/agent_loop.py"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return "?"


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="dir for loop_scorecard_<date>.{json,md}")
    ap.add_argument("--baseline", help="also write the md here (the committed baseline)")
    ap.add_argument("--providers", default="anthropic,openai,gemini,groq,openrouter")
    ap.add_argument("--no-stream", action="store_true",
                    help="measure the blocking step path instead of the streamed one")
    ap.add_argument("--cases", default="", help="comma list of case keys (default all)")
    a = ap.parse_args(argv)
    if os.environ.get("ECHO_LOOP_EVALS_LIVE") != "1":
        raise SystemExit("refusing: live mode is opt-in (ECHO_LOOP_EVALS_LIVE=1)")

    for k in list(os.environ):
        if _SENSITIVE_ENV.search(k) and k not in _PROVIDER_KEY_ENV:
            os.environ.pop(k, None)
    os.environ["ECHO_EXTERNAL_TOOLS"] = "1"   # this process only
    # Loop knobs come ONLY from each case's env (Case.env) — an inherited
    # ECHO_CONTEXT_COMPACT=1 armed the fold (and its system-prompt note) on
    # every case of the diagnose run, so cases measured different
    # conditions on different boxes.
    for k in _LOOP_KNOBS:
        os.environ.pop(k, None)
    if a.no_stream:
        os.environ["ECHO_EXTERNAL_STREAM"] = "0"

    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    root = Path(f"/tmp/loop-evals-{stamp}")
    root.mkdir(mode=0o700)
    cases = [c for c in E.CASES if not a.cases or c.key in a.cases.split(",")]
    models = _models()
    date = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    card = {"date": date, "scratch": str(root), "loop_sha": _loop_sha(),
            "cases": [c.key for c in cases], "stream": not a.no_stream,
            "providers": []}
    for p in [x.strip() for x in a.providers.split(",") if x.strip()]:
        print(f"provider {p} ({models.get(p)})", flush=True)
        card["providers"].append(run_provider(p, models[p], root, cases,
                                              stream=not a.no_stream))

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"loop_scorecard_{date}.json").write_text(json.dumps(card, indent=1))
    md = render_md(card)
    (out / f"loop_scorecard_{date}.md").write_text(md)
    if a.baseline:
        Path(a.baseline).write_text(md)
    print(md)
    return card


if __name__ == "__main__":
    main()
