"""Run a single Teams Neo turn in a CLEAN subprocess, AS THE SERVICE USER.

Invoked by routes/teams._run_brain_subprocess as::

    python -m neo.web.teams_worker <params_json_path>

Why a subprocess: identical reason to ``neo.web.neo_worker`` — the SDK runner
backend returns an empty result when run inside the web app's long-lived asyncio
server / as root, but works in a fresh process spawned as the service user
(the cred-synced ~/.claude lives in that user's home). The Teams webhook can't post
``runner.run`` output directly because of that, so it shells out here.

Unlike neo_worker (which posts to Slack/web), this worker just RUNS the brain
and prints the reply as JSON on a sentinel-delimited last line; the parent
(routes/teams.py) reads it, applies the sensitivity gate, and posts the result
back to the Teams conversation via the Bot Framework connector.

params JSON: {prompt, workspace, session_uuid, resume, thread_ts,
              task_number, base_prompt}
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Sentinel so the parent can find our JSON result even if the SDK/runner emit
# other chatter on stdout.
RESULT_MARKER = "===TEAMS_RESULT==="


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python -m neo.web.teams_worker <params_json_path>", file=sys.stderr)
        return 2
    params = json.loads(Path(sys.argv[1]).read_text())

    # SDK reads the cred-synced OAuth session from ~/.claude.
    from neo.core.paths import service_home as _svc_home
    os.environ.setdefault("HOME", _svc_home())
    # The CLI backend spawns the `claude` binary from PATH. The web app's inherited
    # env doesn't carry the service user's local bin (and can't reach root's),
    # so prepend the service user's own claude install.
    os.environ["PATH"] = _svc_home() + "/.local/bin:" + os.environ.get("PATH", "")

    repo_root = Path(__file__).resolve().parent.parent.parent
    sys.path.insert(0, str(repo_root))

    reply, session_id, error = "", "", None
    try:
        from neo.core import runner  # type: ignore
        from neo.core.storage import Store  # type: ignore

        from neo.core import paths as _paths

        db = os.environ.get("NEO_STATE_DB") or _paths.state_db_path()
        store = Store.system(Path(db), reason="teams worker")

        # Self-heal a non-writable workspace: dirs created during the earlier
        # inline-run era are root-owned, so this echo-user process can't write
        # its task log there ("[Errno 13] Permission denied"). Fall back to a
        # fresh, echo-owned sibling path. Continuity isn't affected — Teams runs
        # fresh every turn anyway.
        ws = Path(params["workspace"])
        if ws.exists() and not os.access(ws, os.W_OK):
            tn = params.get("task_number") or "x"
            ws = ws.parent / f"{ws.name}-e{tn}"
        ws.mkdir(parents=True, exist_ok=True)
        params["workspace"] = str(ws)

        result = runner.run(
            prompt=params["prompt"],
            workspace=Path(params["workspace"]),
            session_uuid=params.get("session_uuid"),
            resume=bool(params.get("resume")),
            extra_flags=["--append-system-prompt", params.get("base_prompt", "")],
            store=store,
            thread_ts=params.get("thread_ts"),
            task_number=params.get("task_number"),
            requester_email=params.get("requester_email") or None,
            # CLI backend: the SDK backend exits 1 intermittently under the web app's
            # spawn context (verified), while the CLI path is stable in the exact
            # same env. Neo bypasses claude.ai MCPs anyway, so the CLI backend's
            # no-MCP limitation is moot — it answers from local tools + Neo's
            # own integrations.
            backend="cli",
        )
        reply = getattr(result, "final_text", None) or ""
        session_id = getattr(result, "session_id", "") or ""
        error = getattr(result, "error", None)
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"

    sys.stdout.write(
        "\n" + RESULT_MARKER + "\n"
        + json.dumps({"reply": reply, "session_id": session_id, "error": error})
        + "\n"
    )
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
