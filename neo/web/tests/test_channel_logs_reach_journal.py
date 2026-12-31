"""Email and Slack handler logs reach the journal (item 4).

A unit's journal is its stderr. The email poll runs as a scheduled job: a
CHILD of neo-sessions started with capture_output, and previously, a
successful run's output was dropped, so ``journalctl -u neo-sessions`` never
showed which mail the email channel answered. Slack handlers log in-process
(neo-slack via bot.py, or neo-sessions via slack_host) through the root
handler. These tests run the real processes' logging and read their stderr.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.domain import scheduled_jobs as sj  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


def _clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEO_AUTORECORD_ROOT", "ECHO_AUTORECORD_ROOT", "PYTHONPATH", "NEO_TURN_TOKEN",
                        "ECHO_TURN_TOKEN")}
    env.update(extra)
    return env


def test_a_successful_jobs_output_is_forwarded(caplog, tmp_path):
    job = {"slug": "email_poll", "cwd": ".", "every_secs": 60, "timeout_secs": 20,
           "argv": [sys.executable, "-c",
                    "import sys; print('email-poll | msg=AAMk1 -> sent (replied)');"
                    "sys.stderr.write('INFO email_channel: RESPOND msg=AAMk1\\n')"]}
    st = _store()
    st.upsert_scheduled_job(dict(job, display_name="x"))
    with caplog.at_level(logging.INFO, logger="scheduled_jobs.output"):
        rec = sj.run_job(st, job, root=tmp_path)
    assert rec["status"] == "ok"
    msgs = [r.getMessage() for r in caplog.records if r.name == "scheduled_jobs.output"]
    assert "[email_poll] email-poll | msg=AAMk1 -> sent (replied)" in msgs
    assert "[email_poll] INFO email_channel: RESPOND msg=AAMk1" in msgs


def test_a_timed_out_jobs_partial_output_is_forwarded(caplog):
    def runner(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1, output=b"email-poll | msg=AAMk2 started\n",
                                        stderr=b"")
    job = {"slug": "email_poll", "argv": ["x"], "timeout_secs": 1}
    with caplog.at_level(logging.INFO, logger="scheduled_jobs.output"):
        rec = sj.run_job(_store(), job, root=Path("/"), runner=runner)
    assert rec["status"] == "timeout"
    assert any("msg=AAMk2 started" in r.getMessage() for r in caplog.records)


def test_forwarding_is_bounded(caplog):
    out = "\n".join(f"line {i}" for i in range(sj.FORWARD_MAX_LINES + 50))
    with caplog.at_level(logging.INFO, logger="scheduled_jobs.output"):
        n = sj.forward_output("j", out, "")
    assert n == sj.FORWARD_MAX_LINES
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs[0] == "[j] (50 earlier output lines not forwarded)"
    assert msgs[-1] == f"[j] line {sj.FORWARD_MAX_LINES + 49}"


def test_email_channel_log_reaches_the_session_workers_stderr(tmp_path):
    """The whole path: a parent configured like session_worker.main() runs the
    job; the CHILD logs the way the email poll does; the line must come out on
    the PARENT's stderr (= the neo-sessions journal)."""
    child = tmp_path / "child.py"
    child.write_text(textwrap.dedent("""
        import logging
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)s email-poll | %(message)s")
        logging.getLogger("neo.channels.email_channel").info(
            "email_channel: RESPOND msg=JOURNAL-MARKER-1")
    """))
    parent = textwrap.dedent(f"""
        import logging, sys, tempfile
        from pathlib import Path
        sys.path.insert(0, {str(ROOT)!r})
        logging.basicConfig(level=logging.INFO, stream=sys.stderr,
            format="%(asctime)s session-worker %(name)s %(levelname)s %(message)s")
        from neo.domain import scheduled_jobs as sj
        from neo.core.storage import Store
        st = Store(Path(tempfile.mktemp(suffix='.db')))
        job = {{"slug": "email_poll", "cwd": ".", "every_secs": 60, "timeout_secs": 30,
               "argv": [sys.executable, {str(child)!r}]}}
        st.upsert_scheduled_job(dict(job, display_name="x"))
        print(sj.run_job(st, job, root=Path({str(tmp_path)!r}))["status"])
    """)
    p = subprocess.run([sys.executable, "-c", parent], capture_output=True, text=True,
                       timeout=60, env=_clean_env(NEO_STATE_DB=str(tmp_path / "s.db")))
    assert p.stdout.strip().endswith("ok"), p.stderr[-2000:]
    assert "[email_poll]" in p.stderr and "JOURNAL-MARKER-1" in p.stderr, p.stderr[-2000:]


# The Slack half lives in neo/tests/test_slack_logs_reach_journal.py.
