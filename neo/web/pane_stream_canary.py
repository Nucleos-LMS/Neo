"""Device stream canary (Avery).

Every online bridge device is asked, on a schedule, to do the one thing the
right-pane browser needs from it: stream screencast frames. For each device
that reports bridge_ready, the canary

  1. connects over the same CDP path the pane uses (``_cdp_headers`` ->
     ``_desktop_ws_endpoint`` -> ``connect_over_cdp``),
  2. opens a SCRATCH tab in its own background, unfocused window
     (``_new_task_tab`` -- the task-tab primitive, so no user's pane, tab or
     window focus is touched),
  3. loads a tiny animated page, runs ``Page.startScreencast`` for
     ``SAMPLE_SECS`` and counts the frames (acking each one, as the pane does),
  4. closes the scratch tab and disconnects (over CDP ``browser.close()``
     only disconnects; the user's Chrome keeps running).

It records frames/s per device (``status()`` in memory, a JSON file on disk)
and, when a device is ONLINE but produced ZERO frames, raises a
system-health notification to every super admin (bell row, kind
``blocked``, one open row per device via ``ref``), throttled per device and
re-armed once the device streams again.

Why this lives in the web process and not cron: CDP to a desktop travels the
reverse relay (``/ws/desktop/cdp-relay``) that is held open BY this process,
so only this process can reach the devices. It runs as a startup asyncio loop
like the reconcile/automations loops, skips web standbys, and is disabled by
``NEO_STREAM_CANARY_SECS=0``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from neo.domain import browser_door

log = logging.getLogger("neo.stream_canary")

SAMPLE_SECS = 5.0
DEFAULT_INTERVAL_SECS = 600
# One alert per device per window; a device that recovers re-arms at once.
NOTIFY_THROTTLE_SECS = 6 * 3600

# A page that repaints every animation frame, so a healthy screencast always
# has something new to send (a static page can legitimately produce 1 frame).
ANIMATED_PAGE = (
    "data:text/html,"
    "<title>Neo stream canary</title>"
    "<body style=margin:0;background:%23111>"
    "<canvas id=c width=320 height=200></canvas><script>"
    "var c=document.getElementById('c').getContext('2d'),n=0;"
    "function f(){n++;c.fillStyle='hsl('+(n*7%25360)+',70%25,50%25)';"
    "c.fillRect(0,0,320,200);c.fillStyle='%23fff';c.font='40px sans-serif';"
    "c.fillText(n,20,110);requestAnimationFrame(f)}f();</script></body>"
)

_STATUS: dict[str, dict[str, Any]] = {}
_LAST_ALERT: dict[str, float] = {}


def interval_secs() -> int:
    try:
        return int(os.environ.get("NEO_STREAM_CANARY_SECS", DEFAULT_INTERVAL_SECS))
    except ValueError:
        return DEFAULT_INTERVAL_SECS


def status_file() -> Path:
    env = os.environ.get("NEO_STREAM_CANARY_FILE")
    if env:
        return Path(env)
    # The web data dir is the runtime-JSON home (device/runtime state).
    from neo.core import paths as _paths
    return _paths.web_data_dir() / "stream_canary.json"


def status() -> dict[str, dict[str, Any]]:
    """The latest sample per device_id (a copy)."""
    return {k: dict(v) for k, v in _STATUS.items()}


# --- which devices --------------------------------------------------------

def online_bridge_devices() -> list[dict[str, Any]]:
    """Every bridge-ready device, across ALL owners, once each. Goes through
    ``devices.visible_devices`` per owner -- the listing choke point -- so
    presence, cdp_url and the probe-failed flag mean exactly what the pane
    picker sees."""
    from neo.core import devices  # noqa: WPS433

    conn = devices._conn()  # noqa: SLF001 — owner list only
    try:
        owners = [r[0] for r in conn.execute(
            "SELECT DISTINCT owner_email FROM devices WHERE owner_email IS NOT NULL")]
    finally:
        conn.close()
    seen: dict[str, dict[str, Any]] = {}
    for owner in owners:
        try:
            rows = devices.visible_devices(owner)
        except Exception:  # noqa: BLE001 — one bad owner never stops the sweep
            log.warning("stream canary: listing %s failed", owner, exc_info=True)
            continue
        for d in rows:
            did = d.get("device_id")
            if not did or did in seen:
                continue
            if d.get("online") and d.get("bridge_ready") and d.get("cdp_url"):
                seen[did] = d
    return list(seen.values())


# --- one probe ------------------------------------------------------------

async def count_frames(cdp: Any, seconds: float = SAMPLE_SECS) -> int:
    """Run a screencast on an attached CDP session for ``seconds`` and return
    how many frames arrived. Each frame is acked (Chrome stops sending after
    a few unacked frames, which would read as a dead device)."""
    frames = 0

    def _on_frame(ev: dict[str, Any]) -> None:
        nonlocal frames
        data = ev.get("data") or ""
        if data:
            frames += 1
        sid = ev.get("sessionId")
        if sid is not None:
            asyncio.ensure_future(_ack(cdp, sid))

    cdp.on("Page.screencastFrame", _on_frame)
    await cdp.send("Page.startScreencast", {
        "format": "jpeg", "quality": 40, "maxWidth": 640, "maxHeight": 400,
        "everyNthFrame": 1})
    try:
        await asyncio.sleep(seconds)
    finally:
        try:
            await cdp.send("Page.stopScreencast")
        except Exception:  # noqa: BLE001
            pass
    return frames


async def _ack(cdp: Any, sid: Any) -> None:
    try:
        await cdp.send("Page.screencastFrameAck", {"sessionId": sid})
    except Exception:  # noqa: BLE001 — tab closing under us
        pass


async def probe_device(device: dict[str, Any],
                       seconds: float = SAMPLE_SECS) -> dict[str, Any]:
    """Count frames from ``device`` on a scratch tab. Never raises: a failed
    connect is a 0-frame sample carrying the error."""
    from neo.web.routes import browser_session as bs  # noqa: WPS433

    out: dict[str, Any] = {"frames": 0, "error": None}
    try:
        from playwright.async_api import async_playwright  # noqa: WPS433
    except ImportError as e:
        out["error"] = f"playwright unavailable: {e}"
        return out
    pw = await async_playwright().start()
    try:
        hdrs = bs._cdp_headers(device["cdp_url"], device.get("device_id"))  # noqa: SLF001
        ws_url = await bs._desktop_ws_endpoint(device["cdp_url"], hdrs)  # noqa: SLF001
        browser = await pw.chromium.connect_over_cdp(
            browser_door.device_ws(ws_url), timeout=15000, headers=hdrs or None)
        page = None
        try:
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await bs._new_task_tab(context, browser, used_desktop=True)  # noqa: SLF001
            await page.goto(ANIMATED_PAGE, timeout=10000)
            cdp = await context.new_cdp_session(page)
            try:
                out["frames"] = await count_frames(cdp, seconds)
            finally:
                try:
                    await cdp.detach()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
            await browser.close()  # over CDP: disconnects, Chrome stays
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
    return out


# --- alerting -------------------------------------------------------------

def notify_zero_frames(device: dict[str, Any], sample: dict[str, Any],
                       store: Any = None) -> int:
    """Bell every super admin that ``device`` is online but streams nothing.
    Returns how many rows were written. Never raises."""
    try:
        from neo.core import notify_user  # noqa: WPS433
        from neo.core.self_improve import super_admin_emails  # noqa: WPS433
        if store is None:
            # Declared system context: the canary sweeps every owner's devices.
            import os  # noqa: WPS433
            from pathlib import Path  # noqa: WPS433
            from neo.core.paths import state_db_path  # noqa: WPS433
            from neo.core.storage import Store  # noqa: WPS433
            db = os.environ.get("NEO_STATE_DB") or state_db_path()
            store = Store.system(Path(db), reason="pane stream canary")
        label = device.get("label") or device.get("device_id")
        owner = device.get("owner_email") or "unknown owner"
        why = f" ({sample['error']})" if sample.get("error") else ""
        n = 0
        for email in super_admin_emails(store):
            if notify_user.persist_inapp(
                    store, to_email=email, kind="blocked",
                    title=f"System health: {label} is online but streams 0 frames",
                    body=(f"The stream canary opened a scratch tab on {label} "
                          f"({owner}) and counted 0 screencast frames in "
                          f"{SAMPLE_SECS:.0f}s{why}. The right-pane browser on "
                          f"this device will show a frozen or blank view."),
                    url="/app/settings",
                    ref=f"stream-canary:{device.get('device_id')}"):
                n += 1
        return n
    except Exception:  # noqa: BLE001
        log.warning("stream canary: notify failed", exc_info=True)
        return 0


# --- the sweep ------------------------------------------------------------

ListFn = Callable[[], list[dict[str, Any]]]
ProbeFn = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]
NotifyFn = Callable[[dict[str, Any], dict[str, Any]], int]


async def run_once(*, list_devices: Optional[ListFn] = None,
                   probe: Optional[ProbeFn] = None,
                   notify: Optional[NotifyFn] = None,
                   seconds: float = SAMPLE_SECS,
                   now: Optional[float] = None,
                   write: bool = True) -> list[dict[str, Any]]:
    """Sample every online bridge device once (sequentially: one canary
    worker per device and never a pile on the bridge). Returns the samples."""
    list_devices = list_devices or online_bridge_devices
    probe = probe or probe_device
    notify = notify or notify_zero_frames
    try:
        devs = await asyncio.to_thread(list_devices)
    except Exception:  # noqa: BLE001
        log.warning("stream canary: device listing failed", exc_info=True)
        return []
    results = []
    for d in devs:
        did = d.get("device_id")
        try:
            s = await asyncio.wait_for(probe(d, seconds), timeout=seconds + 45)
        except Exception as e:  # noqa: BLE001 — a hang is a 0-frame sample
            s = {"frames": 0, "error": f"{type(e).__name__}: probe timed out"
                 if isinstance(e, asyncio.TimeoutError) else f"{type(e).__name__}: {e}"}
        t = time.time() if now is None else now
        frames = int(s.get("frames") or 0)
        rec = {
            "device_id": did, "label": d.get("label"),
            "owner_email": d.get("owner_email"),
            "frames": frames, "fps": round(frames / seconds, 2) if seconds else 0.0,
            "error": s.get("error"), "at": int(t), "alerted": False,
        }
        if frames == 0:
            last = _LAST_ALERT.get(did)
            if last is None or t - last >= NOTIFY_THROTTLE_SECS:
                try:
                    await asyncio.to_thread(notify, d, rec)
                except Exception:  # noqa: BLE001
                    log.warning("stream canary: notify raised", exc_info=True)
                _LAST_ALERT[did] = t
                rec["alerted"] = True
            log.warning("stream canary: %s online, 0 frames (%s)", did, rec["error"])
        else:
            _LAST_ALERT.pop(did, None)  # recovered: the next outage alerts again
        _STATUS[did] = rec
        results.append(rec)
    if write:
        _write_status()
    return results


def _write_status() -> None:
    p = status_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"devices": _STATUS, "written": int(time.time())},
                                  indent=1, sort_keys=True))
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001 — a status file never breaks the sweep
        log.warning("stream canary: status write failed", exc_info=True)


async def loop(store: Any = None) -> None:
    """The startup loop. First sweep after one interval (never at boot, when
    every device is still reconnecting its relay)."""
    secs = interval_secs()
    if secs <= 0:
        log.warning("stream canary DISABLED (NEO_STREAM_CANARY_SECS<=0)")
        return
    notify: NotifyFn = lambda d, s: notify_zero_frames(d, s, store)  # noqa: E731
    while True:
        await asyncio.sleep(secs)
        try:
            await run_once(notify=notify)
        except Exception:  # noqa: BLE001 — never let the loop die
            log.warning("stream canary sweep failed", exc_info=True)

