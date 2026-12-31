"""Slack handler logs reach the journal (item 4).

Email's half (the scheduled-job child) is neo/web/tests/
test_channel_logs_reach_journal.py. Slack handlers log in-process: the Slack service
runs bot.py, and slack_host imports the same module inside the session worker. A
unit's journal is its stderr, so the test reads a real import's stderr.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("ECHO_AUTORECORD_ROOT", "PYTHONPATH", "NEO_TURN_TOKEN",
                        "ECHO_TURN_TOKEN")}
    env.update(extra)
    return env


def test_slack_handler_log_reaches_stderr(tmp_path):
    """Importing the Slack channel (what the Slack service runs, and what slack_host
    imports inside the session worker) leaves handler loggers emitting INFO to
    stderr."""
    code = textwrap.dedent(f"""
        import logging, sys
        sys.path.insert(0, {str(ROOT)!r})
        import slack_bolt
        _init = slack_bolt.App.__init__
        def init(self, *a, **kw):
            kw.setdefault("token_verification_enabled", False)
            return _init(self, *a, **kw)
        slack_bolt.App.__init__ = init
        from neo.channels.slack import bot
        bot.log.info("slack handler SLACK-MARKER-1")
        logging.getLogger("neo.slack_host").info("slack host SLACK-MARKER-2")
    """)
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       timeout=120, cwd=str(tmp_path), env=_clean_env(
                           SLACK_BOT_TOKEN="xoxb-test", SLACK_APP_TOKEN="xapp-test",
                           NEO_STATE_DB=str(tmp_path / "s.db"),
                           WORKSPACE_BASE=str(tmp_path / "ws"), HOME=str(tmp_path),
                           VULCAN_ENV="test"))
    assert "SLACK-MARKER-1" in p.stderr, p.stderr[-2000:]
    assert "SLACK-MARKER-2" in p.stderr, p.stderr[-2000:]
