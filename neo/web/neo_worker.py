"""Run a single Neo turn for a task in a CLEAN subprocess.

Invoked by routes/tasks._spawn_neo_run as::

    python -m neo.web.neo_worker <task_number>

Why a subprocess: the SDK runner backend silently returns an empty result when
run on a background thread inside the web app's long-lived asyncio server (event-loop
context conflict), but works in a fresh process. So the composer + reaper
dispatch the turn here. The worker reads the task's latest user message as the
prompt (the composer/reaper already appended it), runs Neo, appends the reply,
mirrors to Slack, and flips status to 'done' — all via the shared
``_execute_neo_turn``.
"""
from __future__ import annotations

import os
from neo.core.config import setting
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python -m neo.web.neo_worker <task_number>", file=sys.stderr)
        return 2
    try:
        task_number = int(sys.argv[1])
    except ValueError:
        print("task_number must be an integer", file=sys.stderr)
        return 2

    import logging
    import time as _t

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format=f"%(asctime)s worker[{task_number}] %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("neo.web.echo_worker").info("start ts=%s", int(_t.time()))

    # SDK reads the cred-synced OAuth session from ~/.claude.
    from neo.core.paths import service_home as _svc_home
    os.environ.setdefault("HOME", _svc_home())
    # The CLI backend spawns the `claude` binary from PATH; the web app's inherited
    # env doesn't carry the service user's local bin, so prepend it.
    os.environ["PATH"] = _svc_home() + "/.local/bin:" + os.environ.get("PATH", "")

    repo_root = Path(__file__).resolve().parent.parent.parent
    sys.path.insert(0, str(repo_root))
    from neo.core import paths as _paths
    from neo.core.storage import Store  # type: ignore

    db = os.environ.get("NEO_STATE_DB") or _paths.state_db_path()
    store = Store.system(Path(db), reason="echo worker")

    task = store.get_task(task_number)
    if not task:
        print(f"task {task_number} not found", file=sys.stderr)
        return 1

    # The prompt is normally the task's latest user message (persisted by the
    # composer/reaper before dispatching here). A caller can override it via
    # ECHO_TURN_PROMPT_B64 — used by the email-reply watcher to run a follow-up
    # turn triggered by an inbound reply (which is nobody's "the owner" message).
    prompt = None
    _override = setting("TURN_PROMPT_B64") or ""
    if _override:
        import base64
        try:
            prompt = base64.b64decode(_override).decode("utf-8") or None
        except Exception:
            prompt = None
    if not prompt:
        msgs = store.list_vulcan_messages(task_number)
        for m in reversed(msgs):
            if (m.get("author") or "").lower() not in ("echo", "vulcan", "") and (m.get("body") or "").strip():
                prompt = m["body"]
                break
    if not prompt:
        print(f"task {task_number}: no user message to answer", file=sys.stderr)
        return 1

    # Make the Slack bot token reachable (vault first; an unseeded install
    # still reads the env file, read-only) so the reply mirrors to the linked
    # Slack thread. The web app's env doesn't carry it.
    try:
        from neo.web.reconcile import _ensure_slack_token

        _ensure_slack_token()
    except Exception:
        pass

    from neo.web.routes.tasks import _execute_neo_turn

    _execute_neo_turn(store, task, prompt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
