"""A session connected on one Mac must not replay on another.

A person signed in to an admin site on the connect card
using one Mac. The next bridge run went to their other Mac instead,
where they aren't signed in — both devices were online, so ``pick_device()``
just handed back whichever one heartbeated most recently. ``app_runner``
already pinned a *sandboxed* app run to a recorded ``device`` field
(test_app_device_pinning.py); what was missing was (a) ever WRITING that
field when a connect-card capture completes, and (b) the generic,
non-sandboxed ``social_browser.open_bridge`` path (used by
draft_send.py/contacts_browser.py, not just app_runner) honoring
a pin at all.

These tests pin both halves: the connect-card save handler
(``neo.web.routes.browser_session._pin_capture_device``) writes the capturing
device onto the org_apps record, and ``social_browser.open_bridge``/
``SocialBrowserConfig`` read it back and refuse rather than fall back to
another machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

from neo.web.routes import browser_session as bs  # noqa: E402

ALEX = "alex@example.com"

AIR = {"device_id": "paired-air", "label": "Alex's MacBook Air",
       "cdp_url": "https://air.example", "owner_email": ALEX, "user": ALEX,
       "online": True, "bridge_ready": True, "last_seen": 2000}
MINI = {"device_id": "paired-mini", "label": "Alex's Mac mini",
        "cdp_url": "https://mini.example", "owner_email": ALEX, "user": ALEX,
        "online": True, "bridge_ready": True, "last_seen": 1000}


@pytest.fixture()
def registered_lab(monkeypatch, tmp_path):
    """A browser_session runtime app record, in a throwaway state.db."""
    import importlib

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    # Captured cookies land under the creds dir: never the instance's real one.
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)
    from neo.domain import org_apps
    importlib.reload(org_apps)
    org_apps.add_app({
        "slug": "google_admin_lab", "display_name": "Google Admin (Lab)",
        "kind": "browser_session", "identity_mode": "personal",
        "category": "Admin",
        "login_url": "https://admin.google.com",
        "warm_url": "https://admin.google.com",
    }, created_by=ALEX)
    from neo.domain import social_browser
    importlib.reload(social_browser)
    yield org_apps, social_browser
    importlib.reload(org_apps)
    importlib.reload(social_browser)


# --- write side: the connect-card capture pins the record -------------------

def test_a_capture_on_a_real_device_pins_the_record(registered_lab):
    org_apps, _sb = registered_lab
    bs._pin_capture_device("google_admin_lab", ALEX, dict(AIR))
    assert org_apps.get_spec("google_admin_lab")["device"] == "paired-air"


def test_a_capture_with_no_device_is_a_noop(registered_lab):
    org_apps, _sb = registered_lab
    bs._pin_capture_device("google_admin_lab", ALEX, None)
    assert "device" not in (org_apps.get_spec("google_admin_lab") or {})
    bs._pin_capture_device("google_admin_lab", ALEX, {"label": "no id"})
    assert "device" not in (org_apps.get_spec("google_admin_lab") or {})


def test_a_capture_on_a_non_browser_session_app_is_a_noop(monkeypatch, tmp_path):
    import importlib

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    org_apps.add_app({
        "slug": "some_api", "display_name": "Some API", "kind": "api_key",
        "identity_mode": "personal", "category": "Other",
    }, created_by=ALEX)
    bs._pin_capture_device("some_api", ALEX, dict(AIR))
    assert "device" not in org_apps.get_spec("some_api")


def test_recapturing_on_the_same_device_does_not_rewrite(registered_lab, monkeypatch):
    org_apps, _sb = registered_lab
    bs._pin_capture_device("google_admin_lab", ALEX, dict(AIR))
    calls = []
    monkeypatch.setattr(org_apps, "update_app",
                        lambda *a, **k: calls.append((a, k)))
    bs._pin_capture_device("google_admin_lab", ALEX, dict(AIR))
    assert calls == [], "already pinned to this device — nothing to write"


def test_a_pin_write_failure_never_breaks_the_capture(registered_lab, monkeypatch):
    org_apps, _sb = registered_lab
    monkeypatch.setattr(org_apps, "update_app",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    bs._pin_capture_device("google_admin_lab", ALEX, dict(AIR))  # must not raise


# --- read side: SocialBrowserConfig.load() picks the pin back up ------------

_CAPTURED_COOKIES = (
    '{"_v": 2, "cookies": [{"name": "SID", "value": "y", '
    '"domain": ".google.com", "path": "/", "httpOnly": true}]}'
)


def _write_captured_cookies(sb, slug: str) -> None:
    path = sb._cookies_file_for(slug, ALEX)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_CAPTURED_COOKIES)


def test_load_populates_device_id_from_the_pinned_record(registered_lab):
    org_apps, sb = registered_lab
    bs._pin_capture_device("google_admin_lab", ALEX, dict(AIR))
    _write_captured_cookies(sb, "google_admin_lab")
    cfg = sb.SocialBrowserConfig.load("google_admin_lab", user=ALEX)
    assert cfg.device_id == "paired-air"


def test_load_leaves_device_id_none_when_unpinned(registered_lab):
    org_apps, sb = registered_lab
    _write_captured_cookies(sb, "google_admin_lab")
    cfg = sb.SocialBrowserConfig.load("google_admin_lab", user=ALEX)
    assert cfg.device_id is None


# --- read side: open_bridge honours the pin ----------------------------------

def test_unpinned_open_bridge_keeps_taking_the_freshest_device(registered_lab, monkeypatch):
    """No device_id passed (the pre-fix call shape, and every unpinned caller
    like draft_send.py today) must behave exactly as before:
    whichever device heartbeated most recently, no refusal."""
    _org_apps, sb = registered_lab
    monkeypatch.setattr("neo.core.devices.visible_devices", lambda who: [dict(MINI), dict(AIR)])
    monkeypatch.setattr("neo.core.devices._canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr("neo.core.devices._primary", lambda: ALEX)
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: f"ws://{cdp}/x")

    calls = []

    class _FakeContext:
        pages = []

    class _FakeBrowser:
        contexts = []

        def new_context(self, **k):
            return _FakeContext()

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(ws_url, timeout=None):
                calls.append(ws_url)
                return _FakeBrowser()

    sess = sb.open_bridge(_FakePw(), requester=ALEX, record=False)
    assert sess is not None
    assert calls and "air.example" in calls[0], "Air heartbeated last — must win unpinned"


def test_pinned_open_bridge_refuses_rather_than_falling_back(registered_lab, monkeypatch):
    """The Air is pinned but offline; the Mac mini is online. The run must
    raise, naming the Air -- never silently land on the mini."""
    _org_apps, sb = registered_lab
    down_air = {**AIR, "bridge_ready": False, "online": False, "cdp_url": None}
    monkeypatch.setattr("neo.core.devices.visible_devices",
                        lambda who: [dict(down_air), dict(MINI)])
    monkeypatch.setattr("neo.core.devices._canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr("neo.core.devices._primary", lambda: ALEX)

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(*a, **k):
                raise AssertionError("must refuse before ever dialing out")

    with pytest.raises(sb.PinnedDeviceOffline) as exc:
        sb.open_bridge(_FakePw(), requester=ALEX, device_id="paired-air",
                       record=False)
    assert "MacBook Air" in str(exc.value)
    assert "Mac mini" not in str(exc.value)


def test_pinned_open_bridge_succeeds_when_its_own_device_is_reachable(
    registered_lab, monkeypatch,
):
    _org_apps, sb = registered_lab
    monkeypatch.setattr("neo.core.devices.visible_devices", lambda who: [dict(AIR), dict(MINI)])
    monkeypatch.setattr("neo.core.devices._canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr("neo.core.devices._primary", lambda: ALEX)
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: f"ws://{cdp}/x")

    calls = []

    class _FakeContext:
        pages = []

        def new_page(self):
            raise AssertionError("not needed for this assertion")

    class _FakeBrowser:
        contexts = []

        def new_context(self, **k):
            return _FakeContext()

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(ws_url, timeout=None):
                calls.append(ws_url)
                return _FakeBrowser()

    sess = sb.open_bridge(_FakePw(), requester=ALEX, device_id="paired-air",
                          record=False)
    assert calls and "air.example" in calls[0]
    assert sess is not None
