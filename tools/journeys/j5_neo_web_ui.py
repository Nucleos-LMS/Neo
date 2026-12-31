#!/usr/bin/env python3
"""J5 — Neo web UI (~30s, $0).

Live mode: headless Chromium hits the instance (NEO_PUBLIC_BASE_URL), mock-OAuth via
a test session cookie, lands on /tasks.

Deterministic mode (default) drives the real web app (FastAPI) via
``TestClient`` with a fake OAuth login (the proven pattern from the
web suite's scaffold tests) and parses the tracked nginx config for the security
headers (which nginx adds, not the app — same source-of-truth the existing
test_nginx_echo_security_headers uses).

Assert:
  * HTTP 200 on /tasks
  * /clickup → 301 /tasks?source=clickup (ticket
    vulcan-tech-debt-csp-and-ux-cleanup #5b retired the standalone grid;
    the redirect is the only contract the journey still pins)
  * all 5 security headers present (in tools/nginx/neo.conf)
  * /tasks renders ≥1 task card
"""
from __future__ import annotations

import re
import time
from pathlib import Path

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.journeys._harness import (  # noqa: E402
    REPO_ROOT,
    JourneyOutcome,
    JourneyResult,
    finalize,
    run_main,
    scan_anti_patterns,
)

JOURNEY = "j5"

_NGINX_CONF = REPO_ROOT / "tools" / "nginx" / "neo.conf"
_REQUIRED_HEADERS = (
    "Strict-Transport-Security",
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Referrer-Policy",
    "Content-Security-Policy",
)


def _echo_https_block(conf: str) -> str | None:
    depth, start, blocks = 0, None, []
    for i, ch in enumerate(conf):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                blocks.append(conf[start + 1 : i])
                start = None
    for body in blocks:
        if (re.search(r"\bserver_name\s+(?!_\s*;)[\w.-]+\.[a-z]{2,}\s*;", body)
                and re.search(r"\blisten\s+443\s+ssl\b", body)):
            return body
    return None


def nginx_security_headers() -> list[str]:
    """Return the subset of the 5 required headers declared (with ``always``)
    in the named (public host) 443 server block."""
    if not _NGINX_CONF.exists():
        return []
    block = _echo_https_block(_NGINX_CONF.read_text())
    if not block:
        return []
    present = []
    for name in _REQUIRED_HEADERS:
        if re.search(
            r"add_header\s+" + re.escape(name) + r'\s+"[^"]*"\s+always\s*;',
            block,
            re.IGNORECASE,
        ):
            present.append(name)
    return present


def evaluate(
    *,
    tasks_status: int,
    clickup_status: int,
    clickup_location: str | None,
    tasks_cards: int,
    headers_present: list[str],
    body_sample: str = "",
) -> JourneyOutcome:
    aps = scan_anti_patterns(body_sample)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns in page: {aps}")
    if tasks_status != 200:
        return JourneyOutcome(False, [], f"/tasks returned {tasks_status}, not 200")
    if clickup_status != 301:
        return JourneyOutcome(
            False, [], f"/clickup returned {clickup_status}, not 301 (redirect contract)",
        )
    if clickup_location != "/tasks?source=clickup":
        return JourneyOutcome(
            False, [], f"/clickup Location header is {clickup_location!r}, "
            f"not '/tasks?source=clickup'",
        )
    missing = [h for h in _REQUIRED_HEADERS if h not in headers_present]
    if missing:
        return JourneyOutcome(False, [], f"missing security header(s): {missing}")
    if tasks_cards < 1:
        return JourneyOutcome(False, [], "/tasks rendered 0 task cards")
    return JourneyOutcome(
        True,
        [],
        f"/tasks={tasks_cards} cards, /clickup→301, "
        f"{len(headers_present)}/5 headers",
    )


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


class _StubClickup:
    class ClickUpDisabled(RuntimeError):
        pass

    def __init__(self, tasks):
        self.tasks = tasks

    def list_tasks(self, **kwargs):
        return list(self.tasks)

    def find_member(self, name):
        return []


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    import importlib
    import os
    import sys
    import tempfile

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    if live:  # pragma: no cover — needs headless Chromium + a live instance
        raise NotImplementedError("J5 --live drives headless Chromium against prod")

    fd, db_path = tempfile.mkstemp(prefix="j5-vulcan-", suffix=".db")
    os.close(fd)
    try:
        os.unlink(db_path)
    except OSError:
        pass
    # Restored in the finally below so J5 doesn't leak its DB into a shared
    # pytest process / a later journey.
    _prev_state_db = os.environ.get("NEO_STATE_DB")
    os.environ["NEO_STATE_DB"] = db_path
    os.environ["VULCAN_ALLOWED_EMAILS"] = "owner@example.com"
    os.environ["VULCAN_SESSION_SECRET"] = "journey-secret-not-prod"
    os.environ.setdefault("GOOGLE_CLIENT_ID", "g-id")
    os.environ.setdefault("GOOGLE_CLIENT_SECRET", "g-secret")
    os.environ.setdefault("MICROSOFT_CLIENT_ID", "m-id")
    os.environ.setdefault("MICROSOFT_CLIENT_SECRET", "m-secret")

    from fastapi.testclient import TestClient

    from neo.core.storage import Store  # type: ignore

    # Seed one task so /tasks has a card to render.
    store = Store.system(Path(db_path), reason="journey harness")
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts="j5-thread",
        session_uuid="j5-sess",
        conversation_id="C_J5",
        local_task_id="L0",
        user_message="J5 seed: ping Alex about the Acme follow-up",
        now=now,
        task_kind="dm_claude",
    )
    store.update_task(n, summary="J5 seeded task", now=now)

    import neo.web.app as vulcan_app_mod  # type: ignore

    importlib.reload(vulcan_app_mod)
    import neo.web.routes.clickup as clickup_mod  # type: ignore

    importlib.reload(clickup_mod)

    app = vulcan_app_mod.create_app()
    app.state.store = Store.system(Path(db_path), reason="journey harness app store")
    # The app now holds its own Store handle; the env var is no longer needed,
    # so restore it to avoid leaking J5's DB into a shared pytest process.
    if _prev_state_db is None:
        os.environ.pop("NEO_STATE_DB", None)
    else:
        os.environ["NEO_STATE_DB"] = _prev_state_db
    app.state.oauth = _FakeOAuth({"email": "owner@example.com", "name": "Avery"})
    clickup_mod._clickup_module = lambda: _StubClickup(  # type: ignore[assignment]
        tasks=[
            {
                "id": "T1",
                "name": "J5 ClickUp card",
                "url": "https://app.clickup.com/t/T1",
                "status": {"status": "open"},
                "priority": {"priority": "normal"},
                "due_date": None,
                "assignees": [{"username": "avery"}],
            }
        ]
    )

    client = TestClient(app, base_url="https://testserver")
    login = client.get("/auth/google/callback?code=x", follow_redirects=False)
    # LEGACY UI RETIRED: browsers are redirected to /app/tasks,
    # so this journey checks the JSON the React app actually renders from —
    # plus the redirect itself, so a silent revert of either is caught.
    tasks_redirect = client.get("/tasks", follow_redirects=False)
    tasks_resp = client.get("/tasks", headers={"accept": "application/json"})
    # /clickup is now a 301 → /tasks?source=clickup; don't follow so we
    # can pin both the status code and the Location header.
    clickup_resp = client.get("/clickup", follow_redirects=False)

    tasks_body = tasks_resp.text
    try:
        tasks_cards = len(tasks_resp.json().get("tasks") or [])
    except Exception:  # noqa: BLE001
        tasks_cards = 0
    if tasks_redirect.status_code != 302 or \
            tasks_redirect.headers.get("location") != "/app/tasks":
        tasks_cards = 0  # the retirement redirect regressed — fail the journey

    outcome = evaluate(
        tasks_status=tasks_resp.status_code,
        clickup_status=clickup_resp.status_code,
        clickup_location=clickup_resp.headers.get("location"),
        tasks_cards=tasks_cards,
        headers_present=nginx_security_headers(),
        body_sample=tasks_body[:4000],
    )
    if login.status_code != 302 and outcome.passed:
        outcome = JourneyOutcome(
            False, [], f"mock-OAuth login returned {login.status_code}, not 302"
        )
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.0)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
