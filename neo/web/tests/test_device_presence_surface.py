"""The web app's device surfaces read /api/desktop/status — pin that contract.

WHAT THIS GUARDS. Phase G rewrote /api/desktop/status to
return four scalars and rebuilt device management on the SERVER-RENDERED
/integrations page. But the React app at /app — the one actually in use — has
two surfaces that read the ``devices`` ARRAY from that endpoint:

  * Settings › "Connected devices"  (SettingsPage.tsx)
  * the connect card's "Runs on" picker  (ConnectCard.tsx)

Both do ``Array.isArray(d.devices) ? d.devices : []``, so a payload without the
key doesn't error — it renders "No devices paired yet" and "Auto — Neo cloud
(no desktop online)" forever. A security fix silently removed a feature, and
nothing failed: no test asserted the shape the client consumes.

Phase G also began rejecting PRESENCE-ONLY beats (a heartbeat with no cdp_url)
with 400 bad_cdp_url. Those beats are the entire reason a paired Mac with a
dead tunnel can report "app online — bridge off" instead of disappearing, so
the registry emptied out as tunnels cycled.

These tests pin the client contract in both directions: the payload keeps the
key AND stays owner-scoped, because a member must never see another
person's device.
"""
import os
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    HARP, ALEX, _login, _pair_and_register, app, client, env,
)

_SPA = Path(__file__).resolve().parents[3] / "web" / "src"


# --- the contract the React app actually consumes ------------------------------

def test_status_returns_the_devices_array(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    body = client.get("/api/desktop/status").json()
    assert isinstance(body.get("devices"), list), (
        "Settings and the runtime picker both read d.devices; without the key "
        "they render empty instead of failing"
    )
    assert [d["device_id"] for d in body["devices"]] == [device_id]
    assert body["online"] is True and body["label"]  # back-compat scalars


def _top_level_fields(block: str) -> set[str]:
    """Field names at DEPTH 1 of a TS type literal.

    Brace-counted rather than cut at the first ``}``: a nested field (the
    iMessage relay's status block is one) ends the naive slice early AND
    contributes its inner keys as if they were top-level, so the guard then
    demands ``running``/``lastError`` at the root of the payload and fails on
    a change that is entirely correct. Depth is the only thing
    that distinguishes "the SPA reads d.imessage" from "the SPA reads
    d.imessage.running"; only the former is this endpoint's contract.
    """
    fields: set[str] = set()
    depth = 0
    for line in block.splitlines():
        opens, closes = line.count("{"), line.count("}")
        if depth == 1:
            m = re.match(r"\s*(\w+)\??:", line)
            if m:
                fields.add(m.group(1))
        depth += opens - closes
        if depth <= 0 and fields:
            break
    return fields


def test_every_field_the_spa_renders_is_present(client, app, env):
    """Derived from the SPA source, so a future field addition fails HERE
    rather than rendering as undefined in front of a user."""
    _login(client, app, ALEX, role="super_admin")
    _pair_and_register(client)
    dev = client.get("/api/desktop/status").json()["devices"][0]

    decl = (_SPA / "pages" / "SettingsPage.tsx").read_text()
    block = decl[decl.index("type DesktopDevice = {"):]
    fields = _top_level_fields(block)
    assert fields, "could not parse the SPA's device type"
    missing = sorted(f for f in fields if f not in dev)
    assert not missing, f"payload is missing fields the SPA renders: {missing}"


def _all_paths(app):
    """Every registered path, flattened.

    Not simply ``{r.path for r in app.routes}``: this FastAPI wraps an
    included router in an _IncludedRouter with no ``path``, so the naive
    version silently yields almost nothing and the assertion below passes
    vacuously — the same shape of bug as the one under test.
    """
    out, stack = set(), list(app.routes)
    while stack:
        r = stack.pop()
        p = getattr(r, "path", None)
        if isinstance(p, str):
            out.add(p)
        inner = getattr(r, "original_router", None) or getattr(r, "app", None)
        stack.extend(getattr(inner, "routes", []) or [])
    return out


def test_spa_calls_a_route_that_exists(app):
    """Unpair posted to DELETE /api/desktop/devices/{label}, which Phase G
    deleted when management moved to /api/devices/{device_id}."""
    called = set()
    for f in ("pages/SettingsPage.tsx", "components/live/ConnectCard.tsx"):
        called |= set(re.findall(r"fetch\(\s*[`'\"](/api/[^`'\"$]+)",
                                 (_SPA / f).read_text()))
    routes = _all_paths(app)
    assert "/api/desktop/status" in routes, "route enumeration itself is broken"
    for path in sorted(called):
        # A template literal is truncated at the ${...}, so a call site may
        # yield a PREFIX of the real route.
        stem = path.rstrip("/")
        assert any(r == path or r.startswith(stem) for r in routes), (
            f"the web app calls {path} and no route serves it"
        )


# --- presence beats ------------------------------------------------------------

def test_presence_only_beat_is_accepted_and_visible(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    r = client.post("/api/desktop/pair", json={"label": "Mini"})
    tok = r.json()
    r2 = client.post("/api/desktop/register", json={
        "secret": tok["token"], "label": "Mini", "version": "0.4.0",
        "platform": "darwin", "bridge": {"running": False,
                                         "lastError": "cloudflared exited"},
    })
    assert r2.status_code == 200, r2.text

    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["online"] is True, "the app IS beating — it must not read offline"
    assert dev["bridge_ready"] is False, "no tunnel = not dispatchable"
    assert dev["bridge_running"] is False
    assert dev["bridge_error"] == "cloudflared exited"
    assert dev["version"] == "0.4.0" and dev["platform"] == "darwin"


def test_a_dead_tunnel_stops_being_dispatchable(client, app, env):
    """The failure this prevents: dispatching a browser run at a CDP URL that
    stopped existing two beats ago."""
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    from neo.core import devices as dv
    assert dv.pick_device(ALEX)["device_id"] == device_id

    r = client.post("/api/desktop/pair", json={"label": "Owners-Mac-mini.local"})
    client.post("/api/desktop/register", json={
        "secret": r.json()["token"], "label": "Owners-Mac-mini.local",
        "bridge": {"running": False},
    })
    assert dv.pick_device(ALEX) is None, "tunnel gone → nothing to dispatch to"
    dev = [d for d in dv.visible_devices(ALEX) if d["label"] == "Owners-Mac-mini.local"][0]
    assert dev["online"] is True and dev["cdp_url"] is None


def test_sparse_beat_keeps_known_version(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    r = client.post("/api/desktop/pair", json={"label": "Mini"})
    tok = r.json()["token"]
    for body in ({"version": "0.4.0", "cdp_url": "https://t.example/cdp"},
                 {"cdp_url": "https://t.example/cdp"}):
        client.post("/api/desktop/register", json={"secret": tok, "label": "Mini", **body})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["version"] == "0.4.0", "one sparse beat must not blank the version"


# --- the security property Phase G existed to establish, still true -----------

def test_the_restored_array_is_still_owner_scoped(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)

    _login(client, app, HARP, role="guest")
    body = client.get("/api/desktop/status").json()
    assert body["devices"] == [], "another person's box must be invisible"
    assert body["label"] is None

    from neo.core import devices as dv
    dv.share_device(device_id, HARP, shared_by=ALEX)
    body = client.get("/api/desktop/status").json()
    assert [d["device_id"] for d in body["devices"]] == [device_id]
    assert body["devices"][0]["owned"] is False


def test_unpair_is_owner_only(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    from neo.core import devices as dv
    dv.share_device(device_id, HARP, shared_by=ALEX)

    _login(client, app, HARP, role="guest")
    r = client.delete("/api/desktop/devices/Owners-Mac-mini.local")
    assert r.status_code == 404, "a share is not ownership"
    assert dv.get_device(device_id) is not None

    _login(client, app, ALEX, role="super_admin")
    r = client.delete("/api/desktop/devices/Owners-Mac-mini.local")
    assert r.status_code == 200 and r.json()["removed"] >= 1
    assert dv.get_device(device_id) is None


def test_a_quiet_mac_is_not_reported_online(client, app, env, monkeypatch):
    """The display must not reuse the 6h dispatch TTL, or Settings says
    "online, bridge ready" long after the app quit. A Mac that has not beaten for minutes is NOT running Neo."""
    _login(client, app, ALEX, role="super_admin")
    _pair_and_register(client)
    from neo.core import devices as dv
    dev = dv.visible_devices(ALEX)[0]
    assert dev["online"] is True and dev["quiet"] is False

    real = dv.time.time
    monkeypatch.setattr(dv.time, "time", lambda: real() + 40 * 60)
    dev = dv.visible_devices(ALEX)[0]
    assert dev["online"] is False, "silent 40 min must not read online"
    assert dev["bridge_ready"] is False
    assert dev["quiet"] is True, "heard from recently enough to call it quiet"
    assert dev["seconds_ago"] >= 40 * 60 - 5


# --- the desktop app's setup self-check (0.8.2+) -------------------------------

_SETUP = {
    "accessibility": False, "screen": "denied", "full_disk": "granted",
    "automation_messages": "unknown", "login_item": True,
    "login_item_disabled": False, "app_name": "Neo", "old_copies": 1,
}


def test_setup_rides_the_beat_into_status(client, app, env):
    """The SPA's "Finish setting up Neo" card reads devices[].setup. A beat
    that carries it must come out the other end, field for field."""
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "Mini"}).json()["token"]
    r = client.post("/api/desktop/register", json={
        "secret": tok, "label": "Mini", "version": "0.8.2", "platform": "darwin",
        "setup": _SETUP,
    })
    assert r.status_code == 200, r.text
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["setup"] == _SETUP


def test_older_build_reports_setup_as_none_and_sparse_beat_keeps_it(client, app, env):
    """None = the build predates the check — the SPA must say "unknown", not
    "everything missing". And once known, a sparse beat must not blank it."""
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "Mini"}).json()["token"]
    client.post("/api/desktop/register", json={"secret": tok, "label": "Mini"})
    assert client.get("/api/desktop/status").json()["devices"][0]["setup"] is None

    client.post("/api/desktop/register",
                json={"secret": tok, "label": "Mini", "setup": _SETUP})
    client.post("/api/desktop/register", json={"secret": tok, "label": "Mini"})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["setup"]["accessibility"] is False, "carried forward, not blanked"


def test_setup_is_bounded_remote_input(client, app, env):
    """Authenticated but remote: unknown keys dropped, statuses from a closed
    set, strings clipped — it lands in the state file every 30 seconds."""
    from neo.core import devices as dv
    out = dv._clean_setup({
        "accessibility": "yes", "screen": "x" * 5000, "full_disk": None,
        "app_name": "N" * 500, "old_copies": 10 ** 9, "evil": {"a": 1},
        "login_item": True,
    })
    assert "evil" not in out
    assert out["accessibility"] is None, "a non-bool is not a grant"
    assert out["screen"] == "unknown"
    assert out["full_disk"] is None, "null = not applicable (non-darwin), kept"
    assert len(out["app_name"]) <= 60
    assert out["old_copies"] == 99
    assert out["login_item"] is True
    assert dv._clean_setup("not a dict") is None
