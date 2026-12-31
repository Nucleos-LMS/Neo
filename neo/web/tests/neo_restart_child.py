"""Child process for test_neo_turn_durability's mid-loop restart test.

Stands in for ``python -m neo.web.neo_worker <tn>``: runs ONE external turn
through ``agent_loop.run_external_turn`` against a scripted fake provider and a
real ``Store`` (sqlite in a tmp dir), so the parent can SIGKILL it mid-loop
and run it again. Not a test module (no ``test_`` prefix).

The fake provider is a pure function of the conversation it is sent: step k
is ``1 + number of assistant messages so far``. Steps 1-3 each call bash to
append ``stepK`` to side_effects.txt; step 4 answers. Every call is appended to
calls.jsonl (``run``, ``step``, the tool results it was sent). With
``HANG_AT_STEP=k`` the provider records step k and then blocks forever, so the
parent knows exactly where the kill lands.

argv: <db> <task_number> <workspace> <calls.jsonl> <run_id> <hang_at_step|0>
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")


def main() -> int:
    db, tn, ws, calls_path, run_id, hang_at = sys.argv[1:7]
    tn_i, hang_i = int(tn), int(hang_at)

    from neo.core.storage import Store  # noqa: WPS433
    from neo.core import agent_loop  # noqa: WPS433
    from neo.core import providers  # noqa: WPS433

    os.environ["ECHO_EXTERNAL_TOOLS"] = "1"
    agent_loop.tool_policy = lambda u, s: agent_loop.OPEN
    providers._api_key = lambda p, u=None: "sk-test"
    # This process has no conftest: the administrator's yes to the AI company
    # is taken as given here too (it is tested in test_ai_permission.py).
    from neo.core import ai_consent  # noqa: WPS433
    ai_consent.allows = lambda *a, **k: True
    # the real turn env would resolve the principal through the DB; the
    # bash tool here only needs a shell.
    agent_loop._turn_env = lambda u, s, t, w=None: dict(os.environ)

    def fake_post_chat(spec, key, payload, timeout_sec):
        msgs = payload["messages"]
        step = 1 + sum(1 for m in msgs if m.get("role") == "assistant")
        rec = {
            "run": run_id,
            "step": step,
            "user": next((m["content"] for m in msgs if m.get("role") == "user"), None),
            "tool_results": [m["content"] for m in msgs if m.get("role") == "tool"],
        }
        with open(calls_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if step == hang_i:
            while True:  # the parent SIGKILLs us here
                time.sleep(1)
        if step <= 3:
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{
                    "id": f"call_s{step}", "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps(
                        {"command": f"echo step{step} >> side_effects.txt"})},
                }],
            }}]}
        return {"choices": [{"message": {"role": "assistant",
                                         "content": "all four steps done"}}]}

    agent_loop._post_chat = fake_post_chat

    store = Store(Path(db))
    res = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="SYS",
        context_prompt=os.environ.get("CHILD_CONTEXT", "CTX"),
        workspace=Path(ws), timeout_sec=600,
        user="alex@example.com", store=store, task_number=tn_i,
    )
    print(json.dumps({"final_text": res.final_text, "error": res.error}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
