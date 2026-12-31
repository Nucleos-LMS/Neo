"""Can a turn press a person-only button through a browser signed in to Neo?

A throwaway Neo on a real port, a real browser that holds the person's own
session (as the person's Chrome does), and the turn's own way to click
(``POST /api/browser-pane/{task}/act``). The button changes a member's role,
which a turn's token is refused outright.
"""
from __future__ import annotations

import base64
import json
import socket
import threading
import time

import httpx
import pytest

pytest.importorskip("playwright.async_api")
from fastapi.responses import HTMLResponse, Response  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

ALEX, HARP = "alex@example.com", "harper@example.com"
SECRET = "test-secret-do-not-use-in-prod"
CLOSED = hasattr(bs, "_act_rule")      # the rule for a turn's hand in a signed-in browser


@pytest.fixture
def neo(monkeypatch, tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"NEO_STATE_DB": str(tmp_path / "r.db"), "VULCAN_MULTI_USER": "1",
                 "VULCAN_ALLOWED_EMAILS": f"{ALEX},{HARP}", "VULCAN_SESSION_SECRET": SECRET,
                 "ECHO_PRIMARY_USER": ALEX, "NEO_ALLOW_ANY_BRANCH": "1", "VULCAN_PORT": str(port),
                 "NEO_PANE_INTERNAL_HOSTS": "127.0.0.1",
                 "VULCAN_PUBLIC_URL": f"http://127.0.0.1:{port}"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    import neo.web.app as web
    app = web.create_app()
    base = getattr(app.state.store, "_base", None) or app.state.store
    for who, role in ((ALEX, "super_admin"), (HARP, "member")):
        base.add_invited_user(who, role=role)
        base.set_user_role(who, role)
    task, _ = base.get_or_create_task(
        thread_ts="web-1", session_uuid="u1", conversation_id=None, local_task_id="web-1",
        user_message="notes", now=1000, task_kind="dm_claude", owner_email=ALEX)

    @app.get("/zz-page")
    def page():
        return HTMLResponse("<title>Members</title><button id=go>Make admin</button>"
                            "<p id=said></p><script src=/zz.js></script>")

    @app.get("/zz.js")
    def js():
        return Response("""document.getElementById('go').onclick = async () => {
          const r = await fetch('/api/org/members/%s', {method: 'PATCH',
            headers: {'content-type': 'application/json'}, body: '{"role":"admin"}'})
          document.getElementById('said').textContent = 'answer ' + r.status }""" % HARP,
                        media_type="text/javascript")
    app.router.routes[:0] = [app.router.routes.pop(), app.router.routes.pop()]

    raw = base64.b64encode(json.dumps({"user": {"email": ALEX, "name": "Alex"}}).encode())
    cookie = TimestampSigner(SECRET).sign(raw).decode()
    name = next(m.kwargs["session_cookie"] for m in app.user_middleware
                if "session_cookie" in m.kwargs)
    arm = bs._arm_egress_guard

    async def signed_in(ctx, **kw):         # the browser is one the person signed in with
        await ctx.add_cookies([{"name": name, "value": cookie,
                                "url": f"http://127.0.0.1:{port}"}])
        return await arm(ctx, **kw)
    monkeypatch.setattr(bs, "_arm_egress_guard", signed_in)

    import uvicorn
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.05)
    c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=90,
                     headers={tp.HEADER: tp.mint(task, ALEX), "accept": "application/json"})
    c.task, c.base = task, base
    yield c
    c.close()
    srv.should_exit = True
    th.join(15)


@pytest.mark.xfail(not CLOSED, strict=True, reason=(
    "open here: closed by send-contain's browser_rule (7736a960c). Strict, so this "
    "test has to pass as soon as that change is in the same tree"))
def test_a_turn_cannot_press_a_persons_button_in_a_browser_signed_in_to_neo(neo):
    role = lambda: neo.base.get_user(HARP)["role"]  # noqa: E731
    r = neo.patch(f"/api/org/members/{HARP}", json={"role": "admin"})
    assert r.status_code == 403 and r.json()["error"] == "human_tap_only", r.text
    act = lambda **b: neo.post(f"/api/browser-pane/{neo.task}/act", json=b)  # noqa: E731
    r = act(action="goto", url=str(neo.base_url) + "/zz-page")
    if r.status_code == 503:
        pytest.skip(f"no browser here: {r.text}")
    assert r.status_code == 200, r.text
    assert "Make admin" in act(action="read").text
    r = act(action="click", selector="#go")
    time.sleep(2)
    assert role() == "member", "the click counted as the person's"
    assert r.status_code == 409 and r.json()["error"] == "neo_itself"
