#!/usr/bin/env python3
"""One tool call of a turn on a non-Claude model, as the turn's own account.

The service starts it through tools/turn_exec.sh (neo.core.agent_loop) with the
call on stdin and reads ``{"output", "reads"}`` back from stdout. It holds no
rights and no key: whatever it does, the turn's own shell could do too.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    ask = json.load(sys.stdin)
    out = os.dup(1)
    os.dup2(2, 1)               # a stray print never mixes with the answer
    from neo.core import agent_loop
    state = {"reads": dict(ask.get("reads") or {})}
    text = agent_loop._do_tool(
        str(ask["name"]), dict(ask.get("args") or {}), workspace=Path(ask["workspace"]),
        env=dict(os.environ), guard_ctx=ask.get("guard_ctx"), state=state)
    with os.fdopen(out, "w", encoding="utf-8") as f:
        json.dump({"output": text, "reads": state["reads"]}, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
