"""Every connect-card flow must auto-resume the asking task on success.

Regression: a user tapped a connect card, signed in, clicked Save — the cookies
landed, the card flipped to Connected, and Neo just sat there. Nothing posted
the "[auto] … reconnected" message into the thread, so the work never
continued.

The pattern existed because ``notify_connection_restored`` (the generic
scan-tasks-by-their-own-connect-card resume) was called from exactly ONE of
the many connect-finish points: the Google secondary-identity callback.
The browser-session saves (both the REST Save route and the streamed
websocket), the Read.AI / Slack / Salesforce OAuth callbacks, and the
Microsoft/Google login persists all completed silently.

The trigger is the save/consent SUCCESS itself (when the
save confirmation is shown) — never the UI.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import neo.web.routes.browser_session as bs  # noqa: E402


# --- platform → connect-card slug -------------------------------------------

def test_platform_maps_to_registry_slug():
    # The connect card's draft_id is connect-<slug>; the browser-session flow
    # only knows the PLATFORM. The registry's start_route pins the mapping.
    assert bs._integration_slug_for("facebook") == "facebook_browser"
    assert bs._integration_slug_for("linkedin") == "linkedin_browser"


def test_unknown_platform_falls_back_to_itself():
    # Runtime app records join PLATFORMS keyed by their own slug already.
    assert bs._integration_slug_for("bill_spend") == "bill_spend"


# --- the save-success fallback actually reaches the notifier ----------------

def test_notify_connected_calls_the_card_scan(monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    calls: list[dict] = []

    def fake_notify(app, *, slug, display_name=None, account=None):
        calls.append({"slug": slug, "display_name": display_name,
                      "account": account})
        return 1

    monkeypatch.setattr(tasks_mod, "notify_connection_restored", fake_notify)

    class _SB:
        PLATFORMS = {"facebook": {"label": "Facebook",
                                  "login_url": "https://www.facebook.com/"}}

    bs._notify_connected(object(), "facebook", _SB(), "alex@example.com")
    assert calls == [{"slug": "facebook_browser", "display_name": "Facebook",
                      "account": "alex@example.com"}]


def test_notify_connected_never_raises(monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(tasks_mod, "notify_connection_restored", boom)

    class _SB:
        PLATFORMS: dict = {}

    # A notify failure must never break the save that just succeeded.
    bs._notify_connected(object(), "facebook", _SB(), None)


# --- the wiring: every success point calls the resume ------------------------

def test_rest_save_route_notifies_on_success():
    src = inspect.getsource(bs.browser_connect_save)
    assert "_notify_connected" in src, (
        "the card's Save button (REST capture) must trigger the auto-resume — "
        "the saved confirmation is the trigger, not the user typing 'done'")


def test_ws_save_notifies_without_a_task_number():
    src = inspect.getsource(bs._run_session)
    assert "_notify_connected" in src, (
        "a streamed save with no ?task= must fall back to the connect-card "
        "scan instead of resuming nothing")


def test_oauth_callbacks_notify():
    root = Path(__file__).resolve().parents[3] / "neo"
    # app_auth.py is the generic /auth/<slug> flow (Slack).
    for name in ("domain/app_plugins/readai/connect.py", "web/routes/app_auth.py",
                 "domain/app_plugins/salesforce/connect.py", "web/routes/auth.py"):
        src = (root / name).read_text()
        assert "notify_connection_restored" in src, (
            f"{name}: a connect card pointed here — its success must "
            f"auto-resume the asking task")
