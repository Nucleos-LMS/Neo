"""Route handlers that never await must not run on the event loop, and the
stall sentry names what the loop is busy with.

After the task list was moved off the loop: the web app's main
thread still sat at 76–93% of a core with ``loop_stalled_secs`` at 2–3 and
every page waiting behind it. 159 ``async def`` handlers contained no
``await`` at all — each one ran its sqlite reads inline on the loop, and at
two requests a second that added up to the loop. A handler with nothing to
await belongs in the thread pool, which is what a plain ``def`` gets from
FastAPI. The sentry's sampler is how the next such thing gets a name
without a 120s stall and a restart.
"""
from __future__ import annotations

import ast
import selectors
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
ROUTES = REPO / "neo" / "web" / "routes"

# Handlers that touch the running loop without awaiting it (create_task,
# websockets) or read the request body: they stay coroutines on purpose.
STAY_ASYNC = {
    ("api.py", "api_create_task"),
    ("api.py", "api_triage_open"),
    ("browser_session.py", "browser_session_page"),
    ("neo_updates.py", "get_updates"),
    ("neo_updates.py", "install_now"),
}
# Whole files whose helpers reach for the loop (``get_event_loop()``).
STAY_ASYNC_FILES = {"teams.py"}


def _router_handlers(path: Path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(isinstance(d, ast.Call) and getattr(getattr(d.func, "value", None), "id", "") == "router"
               for d in node.decorator_list):
            yield node


def _awaits(node) -> bool:
    return any(isinstance(x, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for x in ast.walk(node))


def test_route_handlers_that_never_await_run_off_the_loop():
    offenders = []
    seen = 0
    for path in sorted(ROUTES.glob("*.py")):
        if path.name in STAY_ASYNC_FILES:
            continue
        for node in _router_handlers(path):
            seen += 1
            if isinstance(node, ast.AsyncFunctionDef) and not _awaits(node):
                if (path.name, node.name) not in STAY_ASYNC:
                    offenders.append(f"{path.name}:{node.lineno} {node.name}")
    assert seen > 200, "the scan found too few handlers to be looking at the routes"
    assert not offenders, (
        "async handlers with no await run their sync work ON the event loop; "
        "make them plain def (FastAPI runs those in the thread pool), or add "
        "them to STAY_ASYNC with a reason:\n  " + "\n  ".join(offenders)
    )


def test_the_hot_handlers_are_plain_functions():
    import inspect
    from neo.web.routes import api, app_ui

    for fn in (api.api_tasks, api.api_poll_messages, api.api_list_notifications,
               app_ui.app_root, app_ui.app_file):
        assert not inspect.iscoroutinefunction(fn), fn.__qualname__


def test_app_authz_runs_its_check_off_the_loop_on_its_own_limiter():
    """app_authz is a coroutine on purpose: nginx fires it once per
    app request, and a burst of them (an un-throttled wheel, 305/min) used to
    fill the shared 40-thread pool and stall every other page. It hands the
    whole check to a thread on its OWN CapacityLimiter, so it is still off the
    loop, and a flood of authz can no longer starve the rest of the app."""
    import anyio
    from neo.web.routes import app_ui

    tree = ast.parse(Path(app_ui.__file__).read_text())
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "app_authz")
    awaited = [x.value for x in ast.walk(fn) if isinstance(x, ast.Await)]
    calls = [c for c in awaited if isinstance(c, ast.Call)]
    assert calls, "app_authz awaits nothing: it would run its sqlite on the loop"
    first = calls[0]
    assert ast.unparse(first.func).endswith("to_thread.run_sync"), ast.unparse(first)
    assert ast.unparse(first.args[0]) == "_authorized", "the check itself must be the threaded call"
    kw = {k.arg: ast.unparse(k.value) for k in first.keywords}
    assert kw.get("limiter") == "_AUTHZ_LIMITER"
    assert isinstance(app_ui._AUTHZ_LIMITER, anyio.CapacityLimiter)
    assert app_ui._AUTHZ_LIMITER.total_tokens <= 16


def _sample_main_from_thread(sampler, secs: float) -> None:
    """Sample the main thread from another thread, like the sentry does."""
    main_ident = threading.main_thread().ident
    t_end = time.monotonic() + secs
    while time.monotonic() < t_end:
        sampler.record(sys._current_frames().get(main_ident))
        time.sleep(0.01)


def _spin(secs: float) -> None:
    t_end = time.monotonic() + secs
    while time.monotonic() < t_end:
        sum(range(1000))


def test_loop_sampler_names_the_repo_frame_that_holds_the_main_thread():
    from neo.web.app import _LoopSampler

    sampler = _LoopSampler()
    t = threading.Thread(target=_sample_main_from_thread, args=(sampler, 0.3))
    t.start()
    _spin(0.3)
    t.join()
    snap = sampler.snapshot()
    assert snap["loop_samples"] > 5
    assert snap["loop_busy_pct"] > 50
    top = snap["loop_hot"][0]["where"]
    assert top.startswith("neo/web/tests/test_handlers_off_loop.py:"), top
    assert top.endswith(" _spin"), top


def test_a_main_thread_parked_in_the_selector_counts_as_idle():
    from neo.web.app import _LoopSampler

    sampler = _LoopSampler()
    t = threading.Thread(target=_sample_main_from_thread, args=(sampler, 0.3))
    t.start()
    sel = selectors.DefaultSelector()
    try:
        t_end = time.monotonic() + 0.3
        while time.monotonic() < t_end:
            sel.select(0.05)
    finally:
        sel.close()
    t.join()
    snap = sampler.snapshot()
    assert snap["loop_samples"] > 5
    assert snap["loop_busy_pct"] < 50, snap
    assert not any(h["where"].endswith(" _spin") for h in snap["loop_hot"])


def test_the_sampler_window_rolls_over():
    from neo.web.app import _LoopSampler

    sampler = _LoopSampler(window_secs=10.0)
    sampler._reset(0.0)
    sampler.record(None, now=0.0)
    sampler.record(None, now=5.0)
    assert sampler.snapshot()["loop_samples"] == 2
    sampler.record(None, now=11.0)
    assert sampler.snapshot()["loop_samples"] == 1


@pytest.fixture()
def health_client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from neo.web import app as vulcan_app_mod

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "health-test.db"))
    # The loop sample comes from the stall sentry, OFF by default in tests (conftest).
    monkeypatch.setenv("VULCAN_WATCHDOG_STALL_SECS", "120")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    with TestClient(vulcan_app_mod.create_app(), base_url="https://testserver",
                    client=("127.0.0.1", 50000)) as client:  # ops probe = loopback
        yield client


def test_healthz_reports_the_loop_sample_and_hides_frames_behind_the_proxy(health_client):
    direct = health_client.get("/healthz").json()
    assert "loop_busy_pct" in direct and "loop_samples" in direct
    assert isinstance(direct.get("loop_hot"), list)
    proxied = health_client.get("/healthz", headers={"X-Forwarded-For": "203.0.113.9"}).json()
    # Through the proxy with no admin session: liveness only.
    assert "loop_hot" not in proxied
    assert set(proxied) == {"ok", "loop_stalled_secs", "db_ok", "db_ms"}
