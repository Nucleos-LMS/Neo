"""Device identity — desktop-bridge boxes as PERSONAL-MODE resources.

Phase G of the identity/gating model. Without it the device layer would offer
ANY registered box to ANY user on a connect card. The rule:

  * every device is OWNED by whoever registered it (owner canonicalized via
    the identity resolver at pair/registration time);
  * DEFAULT PRIVATE — nobody else sees or runs on it;
  * shareable PER-PERSON via ``device_shares`` (owner grants an email —
    guests included: sharing a browser-capable box with an external
    collaborator like member@example.com is exactly the intended case);
  * the runtime picker (``pick_device``) only ever returns a device the
    REQUESTER owns or was granted. No match → no device, never someone
    else's box.

The interplay with Phase B: when a member connects THEIR account on a device
the super admin shared with them, the DEVICE stays the super admin's (explicit
share) while the captured session lands in the member's per-user credential vault
(``social_browser.save_session_cookies(..., user=devon)``).

Storage: additive ``devices`` + ``device_shares`` tables in state.db (also
declared in storage.SCHEMA); lazily created here so the web app process and
turn subprocesses never race the schema. Presence (cdp_url/last_seen)
stays in the desktop-bridge runtime file (``desktop_bridge.json``), now with
a per-device ``devices`` map alongside the legacy single-slot fields.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import pwd
import shutil
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Presence TTL — matches the browser_session route's historical value (macOS
# naps the heartbeat timer; a dead tunnel just fails the CDP connect anyway).
DEVICE_TTL_SECS = 6 * 3600

# What a PERSON is told. The app beats every 30s (desktop/bridge.js), so a Mac
# silent for 3 minutes is not running Neo. The status surfaces must not reuse
# the 6h dispatch TTL above, or Settings shows a Mac "online, bridge ready"
# long after its app has quit. Dispatch keeps the long TTL (a napped timer
# with a live tunnel still works); the DISPLAY must not lie.
DEVICE_LIVE_SECS = 180

# How long a run PINNED to one device waits for that device to beat again
# when it is "quiet" (present within DEVICE_TTL_SECS, silent for more than
# DEVICE_LIVE_SECS). macOS naps the 30s heartbeat timer, so a healthy laptop can
# look offline for a few minutes and then beat again on its own.
# A pinned run cannot go to another box, so a short wait beats a refusal.
# Only quiet, known, tunnel-bearing devices are waited for — never unknown,
# unpaired or long-gone ones, and never an unpinned pick.
def _int_setting(name: str, default: int) -> int:
    try:
        from neo.core.config import setting as _setting
        return max(0, int(_setting(name, str(default))))
    except Exception:  # noqa: BLE001 — a bad value must not break import
        return default


PINNED_WAIT_SECS = _int_setting("PINNED_DEVICE_WAIT_SECS", 180)
PINNED_WAIT_POLL_SECS = 5.0

# The published desktop build. Whether a Mac is BEHIND is a fact the server
# can already see — it knows the version every beat reports and it serves the
# manifest the app polls — so it compares the two and offers the update. The
# app self-updates, but it DEFERS while a window is open or the bridge has
# tabs, and a leaked tab holds it forever: without the comparison a Mac can
# stay on an old build indefinitely and nobody sees it.
# tools/publish_desktop.sh writes it under the untracked runtime static dir.
from neo.core import paths as _paths
DESKTOP_MANIFEST = _paths.runtime_static_dir() / "desktop" / "manifest.json"

# An update command is handed to the device ONCE. A redelivery loop would
# reinstall (and relaunch, taking the bridge down) every 30 seconds whenever a
# swap fails to take, so a failed update costs one more tap, never a loop.
UPDATE_REQUEST_TTL_SECS = 3600

# A tap on a device that is NOT running (app quit, Mac asleep) waits for the
# app's next beat instead of being refused. The button must not simply be
# disabled for an offline box — on an iPad a disabled button has no hover
# tooltip, so the tap does nothing and reads as "remote update is broken". A day,
# not forever: a Mac asleep for a week must still not relaunch itself on wake
# for a tap nobody remembers.
OFFLINE_UPDATE_REQUEST_TTL_SECS = 24 * 3600

# The bridge file is WRITTEN by the web app (root) and READ by every process
# that drives the bridge Chrome — the session worker and spawned agents, which run
# as the unprivileged service user. An atomic replace installs a BRAND NEW
# inode, so any ACL granting that user read access dies with the old one: the
# file lands 0600 root:root and `bridge_state()` swallows the PermissionError
# and reports "no bridge" (a scheduled job then cannot see a live, connected
# Mac). Re-granting on every write is
# what makes the grant survive; a one-off `setfacl` is wiped by the next beat.
#
# Historical note: a sibling grant once named an OS account that no longer
# existed, so it was a silent no-op. Resolve the name before use rather than
# trusting a constant: the service user comes from config (paths.service_user()).
ACL_READ_USERS = (_paths.service_user(),)


def _grant_bridge_read(path: Path) -> None:
    """Let the unprivileged service user read the bridge file again.

    Best-effort by design: a presence beat must never fail because the ACL
    could not be set (the write itself is what keeps the device visible in
    the UI). Non-existent candidate users are skipped, and each grant is a
    separate call so one bad name cannot void the others.
    """
    if not shutil.which("setfacl"):
        return
    for user in ACL_READ_USERS:
        try:
            pwd.getpwnam(user)
        except KeyError:
            continue
        try:
            res = subprocess.run(
                ["setfacl", "-m", f"u:{user}:r", str(path)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("devices: setfacl failed for %s", user, exc_info=True)
            continue
        if res.returncode != 0:
            log.warning(
                "devices: setfacl u:%s:r on %s failed rc=%s %s",
                user, path, res.returncode,
                (res.stderr or b"").decode(errors="replace").strip(),
            )


def _primary() -> str:
    return __import__("neo.core.branding", fromlist=["primary_email"]).primary_email()


def _state_db() -> Path:
    return Path(_paths.state_db_path())


def _record_failopen(site: str, requester: str | None) -> None:
    """Phase I-0 telemetry: this requester could not be resolved, so the
    device layer is about to answer as the PRIMARY user. Record the call
    site; change nothing (docs/IDENTITY_V2_PLAN.md Phase I).

    Best-effort by construction — the import is lazy (connections imports
    nothing from here, but a device lookup must not depend on telemetry
    being importable) and every failure is swallowed.
    """
    try:
        from neo.core import connections
        connections.log_principal_failopen(site, person=requester)
    except Exception:  # noqa: BLE001 — telemetry never breaks a device call
        pass


def _who_or_refuse(site: str, requester: str | None) -> str | None:
    """The canonical requester, or None to REFUSE (multi-user phase 2).

    An unresolvable requester used to mean the PRIMARY user here, so a
    member's turn whose identity was lost ran on the instance owner's
    machine. Now it means nobody: no devices, no runtime. The call is still
    recorded as a fail-open site, and NEO_PRINCIPAL_FAILOPEN=1 restores the
    old single-tenant mapping as the rollback switch. Automation that
    genuinely means the org passes connections.AUTOMATION_PRINCIPAL()."""
    who = _canon(requester)
    if who is not None:
        return who
    _record_failopen(site, requester)
    try:
        from neo.core import connections
        if connections.failopen_enabled():
            return _primary() or None
    except Exception:  # noqa: BLE001 — unknown switch state = refuse
        pass
    return None


def _canon(email: str | None) -> str | None:
    e = (email or "").strip().lower()
    if not e:
        return None
    try:
        from neo.core import identity
        return identity.resolve_email(e) or e
    except Exception:  # noqa: BLE001 — resolver unavailable: keep the email
        return e


# Database files whose device tables this process has already created, keyed
# (path, st_dev, st_ino) like org_apps._schema_ready. Previously, every
# _conn() re-ran both CREATE TABLE IF NOT EXISTS, which queue on state.db's
# write lock; this is hit on every 15 s desktop register/status/poll from each
# Mac, and those opens joined the lock convoy.
# A replaced or fresh file (new inode, or empty) is bootstrapped again.
_schema_ready: set[tuple[str, int, int]] = set()
_schema_ready_lock = threading.Lock()


def _schema_key(path: str) -> tuple[str, int, int] | None:
    """None = don't trust the memo: no file, or an empty one."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if st.st_size == 0:
        return None
    return (path, st.st_dev, st.st_ino)


def _conn() -> sqlite3.Connection:
    path = str(_state_db())
    conn = _db_connect(path, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    key = _schema_key(path)
    if key is not None and key in _schema_ready:
        return conn
    try:
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    key = _schema_key(path)
    if key is not None:
        with _schema_ready_lock:
            _schema_ready.add(key)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS devices ("
        " device_id TEXT PRIMARY KEY,"
        " label TEXT,"
        " owner_email TEXT NOT NULL,"
        " created_at INTEGER,"
        " last_seen INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS device_shares ("
        " device_id TEXT NOT NULL,"
        " email TEXT NOT NULL,"
        " shared_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (device_id, email))"
    )


# --- registry writes ----------------------------------------------------------

def upsert_device(device_id: str, *, label: str | None, owner_email: str,
                  last_seen: float | None = None) -> None:
    """Owner-binding registration record. Owner NEVER changes on re-register
    (a heartbeat can't steal a box); label/last_seen refresh."""
    owner = _canon(owner_email) or _primary()
    now = int(time.time())
    seen = int(last_seen or now)
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO devices (device_id, label, owner_email, created_at,"
            " last_seen) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET"
            " label = excluded.label, last_seen = excluded.last_seen",
            (device_id, label, owner, now, seen),
        )
        conn.commit()
    finally:
        conn.close()


def delete_device(device_id: str) -> int:
    """Unpair a device: drop its registry row AND every share of it.

    Ported from prod's DELETE /api/desktop/devices/{label}, which
    keyed on the human LABEL and authorized on "is anyone signed in?" — so any
    signed-in user could unpair anyone's box, the same forgery shape Phase G
    closed for device SELECTION. Keyed on device_id here; the caller must
    prove ownership (routes/devices.py enforces owner-or-super-admin).

    Returns the number of registry rows removed (0 if it was already gone).
    The device's app falls back to signed-in re-pairing on next launch.
    """
    conn = _conn()
    try:
        n = conn.execute("DELETE FROM devices WHERE device_id = ?",
                         (device_id,)).rowcount
        conn.execute("DELETE FROM device_shares WHERE device_id = ?", (device_id,))
        conn.commit()
        return int(n or 0)
    finally:
        conn.close()


def get_device(device_id: str) -> dict[str, Any] | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT device_id, label, owner_email, created_at, last_seen "
            "FROM devices WHERE device_id = ?", (device_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"device_id": row[0], "label": row[1], "owner_email": row[2],
            "created_at": row[3], "last_seen": row[4]}


def share_device(device_id: str, email: str, *, shared_by: str) -> bool:
    """Grant ``email`` use of the device. Guests are allowed BY DESIGN —
    sharing a box with an external collaborator is the intended case."""
    e = _canon(email)
    if not e or "@" not in e:
        return False
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO device_shares "
            "(device_id, email, shared_by, created_at) VALUES (?, ?, ?, ?)",
            (device_id, e, _canon(shared_by), int(time.time())),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def revoke_device_share(device_id: str, email: str) -> bool:
    e = _canon(email)
    conn = _conn()
    try:
        cur = conn.execute(
            "DELETE FROM device_shares WHERE device_id = ? AND email = ?",
            (device_id, e),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_shares(device_id: str) -> list[dict[str, Any]]:
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT email, shared_by, created_at FROM device_shares "
            "WHERE device_id = ? ORDER BY created_at", (device_id,),
        ).fetchall()
    finally:
        conn.close()
    return [{"email": r[0], "shared_by": r[1], "created_at": r[2]} for r in rows]


def visible_device_ids(requester: str | None) -> set[str]:
    """Device ids the requester may see/use: OWNED ∪ SHARED-to-them.
    Unresolved requester → nothing (see _who_or_refuse)."""
    who = _who_or_refuse("devices.visible_device_ids", requester)
    if who is None:
        return set()
    conn = _conn()
    try:
        owned = conn.execute(
            "SELECT device_id FROM devices WHERE owner_email = ?", (who,),
        ).fetchall()
        shared = conn.execute(
            "SELECT device_id FROM device_shares WHERE email = ?", (who,),
        ).fetchall()
    finally:
        conn.close()
    return {r[0] for r in owned} | {r[0] for r in shared}


# --- runtime presence (bridge file) --------------------------------------------

def _creds_dir() -> Path:
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


def _bridge_file() -> Path:
    return _creds_dir() / "desktop_bridge.json"


def _load_bridge() -> dict[str, Any]:
    try:
        data = json.loads(_bridge_file().read_text() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# Device error strings are bounded so one noisy beat cannot bloat the state
# file, but the bound keeps BOTH ends (see _clip_error).
_ERROR_CLIP = 800
_ERROR_HEAD = 120
_ELLIPSIS = " … "


def _write_bridge(data: dict[str, Any]) -> None:
    """Atomically replace the bridge file, then re-grant the service user's
    read access — the grant belongs to the NEW inode, so it must follow the
    replace or the next reader sees 'no bridge'."""
    bf = _bridge_file()
    bf.parent.mkdir(parents=True, exist_ok=True)
    tmp = bf.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(bf)
    _grant_bridge_read(bf)


def _clip_error(text: Any) -> str | None:
    """Bound a device's error string WITHOUT throwing away its reason.

    A head-only clip is worse than useless here. The desktop app sends
    cloudflared's last lines, and cloudflared opens with a multi-hundred-
    character greeting about account-less tunnels; the actual failure is the
    LAST line. Clipping the head kept exactly the greeting (the super admin's Air,
    The diagnostic shipped to explain a dead tunnel arrived
    truncated to the one part that explains nothing). So keep both ends: the
    leading error class, and the trailing reason.
    """
    if not text:
        return None
    s = str(text)
    if len(s) <= _ERROR_CLIP:
        return s
    head = s[:_ERROR_HEAD]
    tail = s[-(_ERROR_CLIP - _ERROR_HEAD - len(_ELLIPSIS)):]
    return head + _ELLIPSIS + tail


_UPDATE_KEYS = ("available", "current", "hold", "installing", "error",
                "auto", "last_check_at", "held_ticks")


def _clean_update(raw: Any) -> dict[str, Any] | None:
    """Keep a known, bounded shape of the app's updater state. The beat is
    authenticated but its body is still remote input: an unbounded dict here
    would land verbatim in the state file every 30 seconds."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k in _UPDATE_KEYS:
        v = raw.get(k)
        if v is None:
            continue
        out[k] = bool(v) if isinstance(v, bool) else (
            int(v) if isinstance(v, int) else str(v)[:300])
    return out or None


_IMESSAGE_KEYS = ("running", "supported", "lastError", "lastSyncAt")


def _clean_imessage(raw: Any) -> dict[str, Any] | None:
    """Bound the iMessage relay's self-report the same way the updater's is.

    The relay is a second, independent half of the desktop app: it reads
    Messages.app's chat.db and pushes rows to /api/desktop/imessage/inbound.
    It has no inbound channel of its own, so until recently its state never
    left the Mac — and the store sat at zero messages with no way to tell a
    relay that was off from one macOS was denying chat.db (Full Disk Access).
    The app already phrases that fix in ``lastError``; this keeps it.
    """
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k in _IMESSAGE_KEYS:
        v = raw.get(k)
        if v is None:
            continue
        out[k] = bool(v) if isinstance(v, bool) else (
            int(v) if isinstance(v, int) else str(v)[:300])
    # Liveness: typed strictly. A non-number newest row or a
    # non-bool sign-in hint is dropped (= unknown), never coerced into a
    # value the Settings line would then warn about or vouch for.
    newest = raw.get("newestMessageAt")
    if isinstance(newest, (int, float)) and not isinstance(newest, bool) \
            and 0 < newest < 1e14:
        out["newestMessageAt"] = int(newest)
    signed = raw.get("signedIn")
    if isinstance(signed, bool):
        out["signedIn"] = signed
    return out or None


# The liveness fields are probed on a slower cadence than the beat (and are
# null for the first minutes after an app restart), so a beat that omits one
# keeps the last value we were told rather than blanking the warning.
_IMESSAGE_STICKY = ("newestMessageAt", "signedIn")


def _merge_imessage(new: dict[str, Any] | None,
                    prev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(new, dict) or not isinstance(prev, dict):
        return new
    merged = dict(new)
    for k in _IMESSAGE_STICKY:
        if k not in merged and k in prev:
            merged[k] = prev[k]
    return merged


IMESSAGE_STALE_DAYS = 3


def imessage_warning(im: Any, now: float | None = None) -> str | None:
    """The one-line liveness warning for a relay that reports itself healthy
    but is not receiving texts (e.g. Messages signed into a different account). None when there is
    nothing to warn about or not enough is known to say."""
    if not isinstance(im, dict) or not im.get("supported") or not im.get("running"):
        return None
    if im.get("lastError"):
        return None  # the relay's own error already names the fix
    if im.get("signedIn") is False:
        return "Messages not signed in"
    newest = im.get("newestMessageAt")
    if isinstance(newest, (int, float)) and not isinstance(newest, bool) and newest > 0:
        now_ms = (time.time() if now is None else now) * 1000
        days = int((now_ms - newest) // 86_400_000)
        if days >= IMESSAGE_STALE_DAYS:
            return f"No new texts on this Mac for {days} days"
    return None


# The desktop app's setup self-check (0.8.2+): what macOS has and hasn't
# granted it, and whether it starts at login. Known keys only, each a small
# enum or bool — the beat is authenticated but still remote input, and this
# lands in the state file every 30 seconds.
_SETUP_BOOL_KEYS = ("accessibility", "login_item", "login_item_disabled")
_SETUP_STATUS_KEYS = ("screen", "full_disk", "automation_messages")
_SETUP_STATUS_VALUES = frozenset({
    "granted", "denied", "not-determined", "restricted", "unknown",
})


def _clean_setup(raw: Any) -> dict[str, Any] | None:
    """Bound the desktop app's setup report (see the SPA's "Finish setting up
    Neo" card). A non-darwin app sends every macOS field as null — that means
    "not applicable", which the SPA must not render as "missing", so nulls are
    KEPT as None rather than dropped."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k in _SETUP_BOOL_KEYS:
        v = raw.get(k)
        out[k] = v if isinstance(v, bool) else None
    for k in _SETUP_STATUS_KEYS:
        v = raw.get(k)
        if v is None:
            out[k] = None
        else:
            v = str(v)[:40]
            out[k] = v if v in _SETUP_STATUS_VALUES else "unknown"
    name = raw.get("app_name")
    out["app_name"] = str(name)[:60] if isinstance(name, str) and name else None
    oc = raw.get("old_copies")
    out["old_copies"] = (max(0, min(int(oc), 99))
                         if isinstance(oc, (int, float)) and not isinstance(oc, bool)
                         else None)
    return out


OLD_DESKTOP = ("this computer's Neo app is older than 0.8.0 and leaves its browser "
               "connection unlocked, so Neo does not use it: update the app")


def _old_desktop_allowed() -> bool:
    from neo.core.config import env_get
    return str(env_get("NEO_ALLOW_OLD_DESKTOP") or "").strip().lower() == "true"


def record_presence(device_id: str, *, cdp_url: str | None = None,
                    label: str | None, owner_email: str,
                    version: str | None = None, platform: str | None = None,
                    arch: str | None = None,
                    bridge_running: bool | None = None,
                    bridge_error: str | None = None,
                    update: dict[str, Any] | None = None,
                    imessage: dict[str, Any] | None = None,
                    setup: dict[str, Any] | None = None,
                    cdp_token: str | None = None,
                    net: str | None = None,
                    recovery: dict[str, Any] | None = None,
                    command_result: dict[str, Any] | None = None,
                    clean_signin: dict[str, Any] | None = None,
                    browser: dict[str, Any] | None = None) -> None:
    """Write this device's runtime endpoint + app presence into the bridge
    file's per-device map.

    ``cdp_url`` is OPTIONAL: the desktop app also sends presence-only beats
    (app running, tunnel not up) so a paired Mac with a broken bridge is
    VISIBLE rather than silent — that distinction is the whole reason the
    settings panel can say "app online — bridge off" instead of "offline".
    A beat carrying no cdp_url therefore CLEARS the stored one: a tunnel that
    died must stop being advertised as ready, or a run gets dispatched at a
    dead endpoint.

    The legacy single-slot top-level fields are refreshed ONLY for the PRIMARY
    user's device, so pre-Phase-G readers (social_browser fallback) keep
    meaning "the super admin's box" and never silently adopt someone else's — and only on
    a beat that actually carries a tunnel, so a presence-only beat leaves that
    slot to age out on its own TTL rather than being wiped.

    ``cdp_token`` is the bearer token the desktop app's CDP gate demands
    (0.8.0+: Chrome runs on a pipe and the gate is the only way in). It is
    bound to the ``cdp_url`` it arrived with, kept ONLY in this runtime file
    (0600 + the service ACL), handed out ONLY by ``cdp_headers`` to a
    server-side connect, and never copied into ``visible_devices`` /
    ``runtime_for`` or any log. A beat that advertises a tunnel WITHOUT a token
    is an app older than 0.8.0 whose CDP is open to anyone holding the URL.
    That browser is not used: the device stays listed, marked
    ``bridge_insecure``, and can still be updated from here (an update rides
    the beat's answer, not the tunnel). NEO_ALLOW_OLD_DESKTOP=true brings the
    old behaviour back.
    """
    token = cdp_token if isinstance(cdp_token, str) and cdp_token else None
    unlocked = bool(cdp_url) and not token
    if unlocked and not _old_desktop_allowed():
        cdp_url = None
        bridge_error = OLD_DESKTOP
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict):
        devices = {}
    owner = _canon(owner_email) or _primary()
    prev = devices.get(device_id) or {}
    entry = {
        "cdp_url": cdp_url or None,
        "label": label or prev.get("label") or "Desktop",
        "last_seen": time.time(),
        "owner_email": owner,
    }
    # Presence detail: carry the previous value forward when a beat omits a
    # field, so one sparse beat doesn't blank a device's version/platform.
    for key, val in (("version", version), ("platform", platform),
                     ("arch", arch)):
        keep = val if val is not None else prev.get(key)
        if keep is not None:
            entry[key] = keep
    if bridge_running is not None:
        entry["bridge_running"] = bool(bridge_running)
    elif "bridge_running" in prev:
        entry["bridge_running"] = prev["bridge_running"]
    # An error is per-beat state, not sticky: a beat that reports no error
    # clears a stale one.
    entry["bridge_error"] = _clip_error(bridge_error)
    # The app's own updater state (newer builds send it). It answers the
    # question the version number alone cannot: the Mac is behind AND it is
    # not installing, because something is holding it. Carried forward when a
    # beat omits it so an older app's sparse beat doesn't blank what we know.
    if update is not None:
        entry["update"] = _clean_update(update)
    elif prev.get("update") is not None:
        entry["update"] = prev["update"]
    # The iMessage relay's self-report, carried forward on a sparse beat for
    # the same reason as ``update``: an older app that doesn't send it must
    # not blank what a newer one already told us.
    if imessage is not None:
        entry["imessage"] = _merge_imessage(_clean_imessage(imessage),
                                            prev.get("imessage"))
    elif prev.get("imessage") is not None:
        entry["imessage"] = prev["imessage"]
    # The app's setup self-check (macOS permissions, login item, old copies).
    # Carried forward on a sparse beat like ``imessage``: an older build that
    # doesn't send it must not blank what a newer one reported.
    if setup is not None:
        entry["setup"] = _clean_setup(setup)
    elif prev.get("setup") is not None:
        entry["setup"] = prev["setup"]
    # Which network the beat came from, as an opaque hash (see net_tag):
    # lets the web app tell "the Mac you are sitting at" from a remote one.
    if net:
        entry["net"] = str(net)[:32]
    elif prev.get("net"):
        entry["net"] = prev["net"]
    # A pending command survives the beat that didn't carry it away yet.
    if prev.get("update_request") is not None:
        entry["update_request"] = prev["update_request"]
    if prev.get("command_request") is not None:
        entry["command_request"] = prev["command_request"]
    # RC-1: the last REAL CDP attempt through this device's relay
    # outlives the beat; a beat alone never proves CDP works.
    if prev.get("cdp_probe") is not None:
        entry["cdp_probe"] = prev["cdp_probe"]
    # 0.8.8+: the browser self-heal ladder's state. Per-beat like
    # bridge_error (a healthy beat sends null and clears it); an older app
    # that never sends the key leaves nothing behind.
    entry["bridge_recovery"] = _clean_recovery(recovery)
    # 0.9.3+: an open clean sign-in window. Per-beat, like the ladder.
    entry["bridge_clean_signin"] = _clean_signin_state(clean_signin)
    # 0.9.4+: WHICH browser the bridge runs (macOS: Neo's own Chrome for
    # Testing, a separate app from the person's Google Chrome). Carried
    # forward on a sparse beat: an older app never sends it.
    if browser is not None:
        entry["bridge_browser"] = _clean_browser(browser)
    elif prev.get("bridge_browser") is not None:
        entry["bridge_browser"] = prev["bridge_browser"]
    # The last remote command the app ran and how it went. Sticky: an app
    # reports it on every beat, and an older app never does.
    if command_result is not None:
        entry["command_result"] = _clean_command_result(command_result)
    elif prev.get("command_result") is not None:
        entry["command_result"] = prev["command_result"]
    if cdp_url and token:
        entry["cdp_token"] = token[:512]
    if cdp_url or unlocked:
        entry["bridge_insecure"] = unlocked
    elif "bridge_insecure" in prev:
        # Presence-only beat: no tunnel to judge, keep what the last one said.
        entry["bridge_insecure"] = prev["bridge_insecure"]
    devices[device_id] = entry
    data["devices"] = devices
    if owner == _primary() and cdp_url:
        data.update({
            "cdp_url": cdp_url, "label": entry["label"],
            "last_seen": time.time(),
        })
        if token:
            data["cdp_token"] = entry["cdp_token"]
        else:
            data.pop("cdp_token", None)
    _write_bridge(data)


# ``bridge_ready`` cannot be heartbeat-only: the device list would say True
# while every connect_over_cdp through that device's relay timed out. The pane now records each real CDP attempt over a
# relay here; a failure with no later success (against the SAME relay url,
# within CDP_PROBE_FAIL_SECS) makes bridge_ready False with a bridge_error.
# A new relay url, a success, or the window passing clears it, so a device
# is never written off for good.
CDP_PROBE_FAIL_SECS = _int_setting("CDP_PROBE_FAIL_SECS", 600)


def note_cdp_attempt(device_id: str | None, cdp_url: str | None, ok: bool,
                     error: Any = None) -> bool:
    """Record the outcome of one real CDP connect to ``device_id`` over
    ``cdp_url``. True when written."""
    if not device_id or not cdp_url:
        return False
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict) or not isinstance(devices.get(device_id), dict):
        return False
    e = devices[device_id]
    prev = e.get("cdp_probe") or {}
    probe = {"ok": bool(ok), "at": time.time(), "url": str(cdp_url).rstrip("/")}
    if not ok:
        probe["error"] = _clip_error(error) or "CDP connect failed"
    if prev.get("ok") is True and ok and time.time() - float(prev.get("at") or 0) < 60:
        return False  # a success just recorded: spare the file write
    e["cdp_probe"] = probe
    _write_bridge(data)
    return True


def _cdp_probe_failed(rt: dict[str, Any]) -> str | None:
    """The bridge_error to show when the last real CDP attempt over the
    device's CURRENT relay failed (recently, no later success); else None."""
    pr = rt.get("cdp_probe")
    if not isinstance(pr, dict) or pr.get("ok") is not False:
        return None
    try:
        if time.time() - float(pr.get("at") or 0) >= CDP_PROBE_FAIL_SECS:
            return None
    except Exception:  # noqa: BLE001
        return None
    if str(pr.get("url") or "") != str(rt.get("cdp_url") or "").rstrip("/"):
        return None  # a newer relay since: unknown, not failed
    when = time.strftime("%H:%M:%SZ", time.gmtime(float(pr.get("at") or 0)))
    return f"CDP via relay failed at {when}: {pr.get('error') or 'connect failed'}"


def drop_cdp_url(device_id: str, cdp_url: str) -> bool:
    """Stop advertising ``cdp_url`` for ``device_id`` (its relay just went
    away), without waiting for the next beat. Only clears the endpoint if it
    is STILL that url: a newer relay or tunnel that already replaced it stays.
    Returns True when something was cleared."""
    url = (cdp_url or "").rstrip("/")
    if not device_id or not url:
        return False
    data = _load_bridge()
    devices = data.get("devices")
    changed = False
    if isinstance(devices, dict) and isinstance(devices.get(device_id), dict):
        e = devices[device_id]
        if str(e.get("cdp_url") or "").rstrip("/") == url:
            e["cdp_url"] = None
            e.pop("cdp_token", None)
            changed = True
    if str(data.get("cdp_url") or "").rstrip("/") == url:
        data["cdp_url"] = None
        data.pop("cdp_token", None)
        changed = True
    if changed:
        _write_bridge(data)
    return changed


def net_tag(ip: str | None) -> str | None:
    """An opaque tag for a client's public IP. Stored per device from its
    heartbeat and compared with the browser's on /api/desktop/status so the
    setup card can show only the Mac the user is sitting at.
    Never returned to a client, never the raw address."""
    ip = (ip or "").strip()
    if not ip or ip == "unknown":
        return None
    return hashlib.sha256(("neo-net:" + ip).encode()).hexdigest()[:16]


def device_nets() -> dict[str, str]:
    """device_id -> the net tag of its last beat. Kept out of visible_devices
    on purpose: that listing is returned by several routes."""
    return {did: rt["net"] for did, rt in _runtime_devices().items()
            if isinstance(rt, dict) and rt.get("net")}


def cdp_headers(cdp_url: str | None,
                device_id: str | None = None) -> dict[str, str]:
    """The HTTP headers a server-side CDP connect to ``cdp_url`` must send.

    ``{"Authorization": "Bearer <token>"}`` when the device's gate issued a
    token for exactly that URL, else ``{}`` (an older app with an open port).
    Callers pass the result straight to the connect and must never log it.

    The token is looked up ONLY on the device being dialled.
    It used to be searched across EVERY device by URL, so a
    member who registered a token-less device advertising the victim's relay
    URL got the victim's bearer sent along with their own connect. With a
    ``device_id`` only that device's entry counts; without one (pre-Phase-G
    callers) only the legacy single slot, which is written for the primary
    user's box alone.
    """
    url = (cdp_url or "").rstrip("/")
    if not url:
        return {}
    data = _load_bridge()
    devices = data.get("devices")
    if device_id:
        e = devices.get(device_id) if isinstance(devices, dict) else None
        entries: list[dict[str, Any]] = [e] if isinstance(e, dict) else []
    else:
        entries = [data]  # legacy top-level slot
    for e in entries:
        if (str(e.get("cdp_url") or "").rstrip("/") == url
                and isinstance(e.get("cdp_token"), str) and e["cdp_token"]):
            return {"Authorization": "Bearer " + e["cdp_token"]}
    return {}


def _version_tuple(v: Any) -> tuple[int, int, int]:
    parts = [int(x) if str(x).isdigit() else 0
             for x in str(v or "").split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def _manifest() -> dict[str, Any]:
    try:
        data = json.loads(DESKTOP_MANIFEST.read_text())
    except FileNotFoundError:  # nothing put in place here: the release's own
        from neo.core import desktop_files
        return desktop_files.offered_manifest()
    except Exception:  # noqa: BLE001 — no manifest = no update to offer
        return {}
    return data if isinstance(data, dict) else {}


def latest_app_version(platform: str | None = None,
                       arch: str | None = None) -> str | None:
    """The desktop version the server publishes FOR THIS BOX, or None.

    Platform-aware on purpose. The manifest's top-level ``version`` describes
    whichever platform was published LAST, and a one-platform release makes it
    a lie about every other: once, a Windows-only 0.6.3 overwrote the
    mac section away, and from then on every Mac was told "0.6.3 available"
    with no mac asset in existence — the Settings button queued an update the
    app could not install and the in-app dialog's Install did nothing at all
    (the super admin's mini sat on 0.4.0). No asset for your platform+arch = nothing
    published for you = you are not behind.

    Called with no platform it keeps the old whole-manifest meaning (what the
    server published most recently), which is what a publish log wants.
    """
    data = _manifest()
    if platform is None:
        v = data.get("version")
        return str(v) if v else None
    key = {"darwin": "mac", "win32": "win"}.get(str(platform))
    sect = data.get(key) if key else None
    if not isinstance(sect, dict):
        return None
    if arch:
        arch_key = "arm64" if str(arch) == "arm64" else "x64"
        if not sect.get(arch_key):
            return None
    elif not (sect.get("arm64") or sect.get("x64")):
        return None
    v = sect.get("version") or data.get("version")
    return str(v) if v else None


_UNSET = object()


def update_available_for(reported: Any, latest: Any = _UNSET) -> bool:
    """Is this device behind the published build? A device that has never
    reported a version is NOT behind — we would be guessing.

    ``latest=None`` means "nothing is published for this box" and answers
    False. It used to mean "go look it up", which silently re-introduced the
    global version for exactly the devices a platform-aware lookup had just
    said had no build — a Mac on 0.4.0 was offered a Windows-only 0.6.3
    anyway. Only omitting the argument looks it up now.
    """
    latest = latest_app_version() if latest is _UNSET else latest
    if not reported or not latest:
        return False
    return _version_tuple(latest) > _version_tuple(reported)


def request_update(device_id: str, *, requested_by: str,
                   version: str | None = None,
                   ttl: float | None = None,
                   force: bool = False) -> dict[str, Any] | None:
    """Record 'install the update now' for a device. The next heartbeat
    response carries it; the app installs without waiting for its own cadence
    and without the hold that defers a background update (a person tapping
    the button IS the decision the hold exists to protect)."""
    version = version or latest_app_version()
    if not version:
        return None
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict) or device_id not in devices:
        return None
    req = {"version": str(version), "at": time.time(),
           "by": _canon(requested_by) or requested_by, "delivered_at": None,
           "ttl": float(ttl or UPDATE_REQUEST_TTL_SECS)}
    if force:
        # 0.8.8+: relaunch even if already on ``version`` (older apps ignore it).
        req["force"] = True
    entry = devices[device_id]
    devices[device_id] = dict(entry, update_request=req)
    data["devices"] = devices
    _write_bridge(data)
    from neo.core import desktop_files
    try:  # have the file here by the time the device asks for it
        desktop_files.prefetch(entry.get("platform"), entry.get("arch"))
    except Exception:  # noqa: BLE001 — the device's own request starts it too
        log.warning("desktop prefetch failed", exc_info=True)
    return req


def _update_request_expired(req: dict[str, Any]) -> bool:
    ttl = req.get("ttl") or UPDATE_REQUEST_TTL_SECS
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        ttl = float(UPDATE_REQUEST_TTL_SECS)
    return time.time() - float(req.get("at") or 0) > ttl


def pop_update_command(device_id: str) -> dict[str, Any] | None:
    """Hand a pending update command to the beating device, exactly once."""
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict):
        return None
    entry = devices.get(device_id) or {}
    req = entry.get("update_request")
    if not isinstance(req, dict) or req.get("delivered_at"):
        return None
    if _update_request_expired(req):
        return None
    req = dict(req, delivered_at=time.time())
    devices[device_id] = dict(entry, update_request=req)
    data["devices"] = devices
    _write_bridge(data)
    out = {"version": req.get("version")}
    if req.get("force"):
        out["force"] = True
    return out


# ---- Remote recovery commands (0.8.8+) ---------------------------
#
# The Update button's twin for a device whose browser is dead. Once,
# the super admin's Mac mini crash-looped its bridge Chrome for 17+ hours while
# the app beat in every 30s; Update was ignored (already current) and nothing
# else could reach it. These ride the heartbeat reply exactly like
# update_now: one pending command per device, handed over ONCE, each with an
# id the app de-duplicates on.
#   restart_browser        kill + relaunch the bridge Chrome
#   reset_browser_profile  clear locks + move crash-prone state aside, relaunch
#                          (args {"full": true}: fresh profile, old one kept)
#   relaunch_app           quit and relaunch the whole app
#   clean_signin           (0.9.3) close the piped bridge Chrome and
#                          open the SAME profile as a plain window at args.url
#                          with NO automation attached, so a person can sign in
#                          to a site that refuses automated browsers (Google:
#                          "This browser or app may not be secure"). The app
#                          brings the bridge back when that window closes, at
#                          args.timeout_mins, or on end_clean_signin.
#   end_clean_signin       close that window now and bring the bridge back
# An app older than 0.8.8 ignores the field; send it an Update instead.
DEVICE_COMMANDS = ("restart_browser", "reset_browser_profile", "relaunch_app",
                   "clean_signin", "end_clean_signin")
COMMAND_MIN_VERSION = "0.8.8"
# Commands newer than the 0.8.8 set: an older app would log "unknown command"
# and do nothing, so the route refuses them up front with app_too_old.
COMMAND_MIN_VERSIONS = {"clean_signin": "0.9.3", "end_clean_signin": "0.9.3"}
CLEAN_SIGNIN_DEFAULT_MINS = 20
CLEAN_SIGNIN_MAX_MINS = 60
CLEAN_SIGNIN_URL_MAX = 2048


def command_min_version(cmd: str | None = None) -> str:
    return COMMAND_MIN_VERSIONS.get(cmd or "", COMMAND_MIN_VERSION)


def clean_signin_args(args: Any) -> dict[str, Any]:
    """Validate clean_signin's args: an http(s) url with no credentials in it,
    and a timeout in whole minutes clamped to 1..60. ValueError otherwise."""
    from urllib.parse import urlsplit
    a = args if isinstance(args, dict) else {}
    url = str(a.get("url") or "").strip()
    if not url:
        raise ValueError("clean_signin needs a url")
    if len(url) > CLEAN_SIGNIN_URL_MAX:
        raise ValueError("clean_signin url is too long")
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise ValueError(f"clean_signin url is not a valid URL: {e}") from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("clean_signin url must be an http(s) URL")
    if parts.username or parts.password:
        raise ValueError("clean_signin url must not carry credentials")
    mins = CLEAN_SIGNIN_DEFAULT_MINS
    raw = a.get("timeout_mins")
    if raw is not None and not isinstance(raw, bool):
        try:
            mins = int(raw)
        except (TypeError, ValueError):
            raise ValueError("timeout_mins must be a whole number of minutes") from None
        mins = max(1, min(CLEAN_SIGNIN_MAX_MINS, mins))
    return {"url": url, "timeout_mins": mins}


def _clean_browser(raw: Any) -> dict[str, Any] | None:
    """The bridge's browser as the app reports it (0.9.4+): kind 'cft' (Neo's
    own browser) or 'chrome', the migration outcome, and any error."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    out: dict[str, Any] = {"kind": kind if kind in ("cft", "chrome") else "unknown",
                           "own_identity": bool(raw.get("ownIdentity"))}
    for k in ("version", "keychain"):
        if isinstance(raw.get(k), str):
            out[k] = raw[k][:32]
    if raw.get("error"):
        out["error"] = _clip_error(raw.get("error"))
    mig = raw.get("migration")
    if isinstance(mig, dict):
        m: dict[str, Any] = {}
        for k in ("cookies", "failed"):
            v = mig.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                m[k] = v
        if mig.get("lost"):
            m["lost"] = str(mig["lost"])[:300]
        out["migration"] = m
    return out


def _clean_signin_state(raw: Any) -> dict[str, Any] | None:
    """The app's open clean sign-in window, as reported on the beat."""
    if not isinstance(raw, dict) or not raw.get("active"):
        return None
    out: dict[str, Any] = {"active": True,
                           "host": str(raw.get("host") or "")[:255]}
    since = raw.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool):
        out["since"] = float(since) / 1000.0 if since > 1e11 else float(since)
    left = raw.get("endsInSecs")
    if isinstance(left, (int, float)) and not isinstance(left, bool):
        out["ends_in_secs"] = int(left)
    return out
COMMAND_REQUEST_TTL_SECS = 15 * 60


def _clean_recovery(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    state = raw.get("state")
    if state in ("recovering", "down"):
        out["state"] = state
    else:
        return None
    for k in ("failures", "retryInSecs"):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = int(v)
    step = raw.get("step")
    if isinstance(step, str):
        out["step"] = step[:40]
    steps = raw.get("steps")
    if isinstance(steps, list):
        out["steps"] = [str(x)[:40] for x in steps[:8]]
    out["reason"] = _clip_error(raw.get("reason"))
    return out


def _clean_command_result(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    cmd = str(raw.get("cmd") or "")
    if cmd not in DEVICE_COMMANDS:
        return None
    at = raw.get("at")
    return {
        "id": str(raw.get("id") or "")[:64],
        "cmd": cmd,
        "ok": bool(raw.get("ok")),
        "error": _clip_error(raw.get("error")),
        # end_clean_signin's "why" (closed by the person / timed out / ...).
        "reason": (str(raw.get("reason"))[:120] if raw.get("reason") else None),
        # The app reports epoch ms.
        "at": (float(at) / 1000.0 if isinstance(at, (int, float)) and at > 1e11
               else (float(at) if isinstance(at, (int, float)) else None)),
    }


def supports_commands(version: Any, cmd: str | None = None) -> bool:
    """Does an app at ``version`` understand restart_browser & co. (or, with
    ``cmd``, that one command)?"""
    return bool(version) and _version_tuple(version) >= _version_tuple(command_min_version(cmd))


def request_command(device_id: str, cmd: str, *, requested_by: str,
                    args: dict[str, Any] | None = None,
                    ttl: float | None = None) -> dict[str, Any] | None:
    """Queue one recovery command for a device's next beat. Replaces any
    command still pending (the newest ask wins). None if the device has no
    runtime entry; ValueError for an unknown command."""
    if cmd not in DEVICE_COMMANDS:
        raise ValueError(f"unknown device command {cmd!r}")
    import uuid
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict) or device_id not in devices:
        return None
    clean_args: dict[str, Any] = {}
    if cmd == "reset_browser_profile" and isinstance(args, dict) and args.get("full"):
        clean_args["full"] = True
    elif cmd == "clean_signin":
        clean_args = clean_signin_args(args)
    req = {"id": uuid.uuid4().hex, "cmd": cmd, "args": clean_args,
           "at": time.time(), "by": _canon(requested_by) or requested_by,
           "delivered_at": None,
           "ttl": float(ttl or COMMAND_REQUEST_TTL_SECS)}
    devices[device_id] = dict(devices[device_id], command_request=req)
    data["devices"] = devices
    _write_bridge(data)
    return req


def pop_device_command(device_id: str) -> dict[str, Any] | None:
    """Hand a pending recovery command to the beating device, exactly once."""
    data = _load_bridge()
    devices = data.get("devices")
    if not isinstance(devices, dict):
        return None
    entry = devices.get(device_id) or {}
    req = entry.get("command_request")
    if not isinstance(req, dict) or req.get("delivered_at"):
        return None
    if _update_request_expired(req):
        return None
    req = dict(req, delivered_at=time.time())
    devices[device_id] = dict(entry, command_request=req)
    data["devices"] = devices
    _write_bridge(data)
    return {"id": req.get("id"), "cmd": req.get("cmd"),
            "args": req.get("args") or {}}


def _command_fields(rt: dict[str, Any]) -> dict[str, Any]:
    """What the Devices panel shows about recovery: the self-heal state,
    whether recovery commands work on this build, and the last command."""
    req = rt.get("command_request") if isinstance(rt.get("command_request"), dict) else {}
    res = rt.get("command_result") if isinstance(rt.get("command_result"), dict) else None
    pending = bool(req and not _update_request_expired(req)
                   and not (res and res.get("id") == req.get("id")))
    return {
        "bridge_recovery": rt.get("bridge_recovery"),
        "bridge_clean_signin": rt.get("bridge_clean_signin"),
        "bridge_browser": rt.get("bridge_browser"),
        "commands_supported": supports_commands(rt.get("version")),
        "clean_signin_supported": supports_commands(rt.get("version"), "clean_signin"),
        "command_pending": (
            {"cmd": req.get("cmd"), "at": _iso(req.get("at")),
             "delivered": bool(req.get("delivered_at"))}
            if pending else None),
        "command_result": (dict(res, at=_iso(res.get("at"))) if res else None),
    }


def _runtime_devices() -> dict[str, dict[str, Any]]:
    """Per-device runtime map, synthesizing a legacy top-level entry (no
    ``devices`` map = pre-Phase-G bridge file) as the PRIMARY user's device."""
    data = _load_bridge()
    devices = data.get("devices")
    out: dict[str, dict[str, Any]] = dict(devices) if isinstance(devices, dict) else {}
    if not out and data.get("cdp_url"):
        out["legacy-primary"] = {
            "cdp_url": data["cdp_url"],
            "label": data.get("label") or "Desktop",
            "last_seen": float(data.get("last_seen") or 0),
            "owner_email": _primary(),
        }
    return out


def _iso(ts: Any) -> str | None:
    """Epoch seconds -> ISO-8601 UTC. The web app slices the first 10 chars
    for a date, so a bare number would render as garbage."""
    try:
        if not ts:
            return None
        return (datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc)
                .isoformat())
    except Exception:  # noqa: BLE001
        return None


def _present(entry: dict[str, Any]) -> bool:
    """The desktop APP has beaten recently — regardless of its tunnel.

    Split from _online deliberately. "App reachable" and "can run a browser
    right now" are different states, and collapsing them is what made a Mac
    with a dead tunnel indistinguishable from a Mac that was never paired.
    """
    try:
        return time.time() - float(entry.get("last_seen") or 0) < DEVICE_TTL_SECS
    except Exception:  # noqa: BLE001
        return False


def _live(entry: dict[str, Any]) -> bool:
    """Beat within DEVICE_LIVE_SECS: the app is actually running right now."""
    try:
        return time.time() - float(entry.get("last_seen") or 0) < DEVICE_LIVE_SECS
    except Exception:  # noqa: BLE001
        return False


def _online(entry: dict[str, Any]) -> bool:
    """Present AND holding a live tunnel — i.e. genuinely dispatchable."""
    try:
        return bool(entry.get("cdp_url")) and _present(entry)
    except Exception:  # noqa: BLE001
        return False


def _update_fields(rt: dict[str, Any], latest: str | None) -> dict[str, Any]:
    """What the Settings panel needs to offer an update: whether this box is
    behind, what it would go to, and WHY it hasn't gone there by itself.

    The hold is the load-bearing half. The app defers a background update
    while a window is open or the bridge has pages, and a leaked tab holds it
    forever — once, an Air sat on 0.5.0 for a day with 30 stale tabs
    while 0.5.1, the build that fixes that very bridge bug, was published. A
    held update and an up-to-date Mac looked exactly alike from the web app.
    """
    up = rt.get("update") if isinstance(rt.get("update"), dict) else {}
    req = rt.get("update_request") if isinstance(rt.get("update_request"), dict) else {}
    return {
        "latest_version": latest,
        "update_available": update_available_for(rt.get("version"), latest),
        "update_hold": up.get("hold"),
        "update_error": up.get("error"),
        "updating": bool(up.get("installing")),
        "auto_update": (None if up.get("auto") is None else bool(up.get("auto"))),
        # A tap that has been handed to the device but whose new version has
        # not arrived yet — the button stays busy instead of re-offering.
        "update_requested_at": _iso(req.get("at")) if req else None,
        # Tapped but not yet handed over (the box has not beaten since) and
        # still inside its window — "Queued", across reloads, not "Update".
        "update_queued": bool(req and not req.get("delivered_at")
                              and not _update_request_expired(req)),
    }


def visible_devices(requester: str | None) -> list[dict[str, Any]]:
    """Devices the requester owns or was granted, with live presence merged.
    THE listing choke point — every 'RUNS ON' surface goes through here."""
    who = _who_or_refuse("devices.visible_devices", requester)
    if who is None:
        return []
    ids = visible_device_ids(who)
    runtime = _runtime_devices()
    out: list[dict[str, Any]] = []
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT device_id, label, owner_email, last_seen, created_at"
            " FROM devices",
        ).fetchall()
    finally:
        conn.close()
    by_id = {r[0]: r for r in rows}
    for did in sorted(ids):
        row = by_id.get(did)
        rt = runtime.get(did) or {}
        # legacy synthesized entry: only the primary may adopt it
        if did not in by_id and did in runtime:
            if runtime[did].get("owner_email") != who:
                continue
        seen = rt.get("last_seen") or (row[3] if row else None)
        out.append({
            "device_id": did,
            "label": (rt.get("label") or (row[1] if row else None) or "Desktop"),
            "owner_email": (row[2] if row else rt.get("owner_email")),
            # online = the app is reachable; bridge_ready = it can drive a
            # browser this second. The settings panel and the runtime picker
            # both need the difference (see _present).
            "online": _live(rt),
            "bridge_ready": _online(rt) and _live(rt) and not _cdp_probe_failed(rt),
            # Heard from within the dispatch TTL but not in the last few
            # minutes: the app has most likely quit or the Mac is asleep.
            "quiet": _present(rt) and not _live(rt),
            "bridge_running": rt.get("bridge_running"),
            "bridge_error": rt.get("bridge_error") or _cdp_probe_failed(rt),
            # Tunnel advertised by an app too old to lock its browser
            # connection. Never the token itself.
            "bridge_insecure": bool(rt.get("bridge_insecure")),
            # The OTHER half of the desktop app. None = this build predates
            # the relay reporting in; that is not the same as "off".
            "imessage": rt.get("imessage"),
            "imessage_warning": imessage_warning(rt.get("imessage")),
            # The app's setup self-check. None = this build predates it
            # (pre-0.8.2) — "unknown", never "everything is missing".
            "setup": rt.get("setup"),
            "version": rt.get("version"),
            "platform": rt.get("platform"),
            "arch": rt.get("arch"),
            "cdp_url": rt.get("cdp_url") if _online(rt) else None,
            "last_seen": seen,
            "seconds_ago": (max(0, int(time.time() - float(seen)))
                            if seen else None),
            # Who it is paired TO and WHEN — the settings panel prints both,
            # and "paired <date>" is how you tell a live box from a stale row.
            "user": (row[2] if row else rt.get("owner_email")),
            "paired_at": _iso(row[4]) if row and len(row) > 4 else None,
            "owned": bool(row and row[2] == who) or (
                did in runtime and runtime[did].get("owner_email") == who
            ),
            **_update_fields(rt, latest_app_version(rt.get("platform"),
                                                     rt.get("arch"))),
            **_command_fields(rt),
        })
    # Legacy bridge entry for the primary user even with no DB row yet.
    if who == _primary() and "legacy-primary" in runtime and not any(
        d["device_id"] == "legacy-primary" for d in out
    ):
        rt = runtime["legacy-primary"]
        out.append({
            "device_id": "legacy-primary", "label": rt.get("label") or "Desktop",
            "owner_email": _primary(), "online": _live(rt),
            "bridge_ready": _online(rt) and _live(rt) and not _cdp_probe_failed(rt),
            "quiet": _present(rt) and not _live(rt),
            "bridge_running": rt.get("bridge_running"),
            "bridge_error": rt.get("bridge_error") or _cdp_probe_failed(rt),
            "bridge_insecure": bool(rt.get("bridge_insecure")),
            "imessage": rt.get("imessage"),
            "imessage_warning": imessage_warning(rt.get("imessage")),
            "setup": rt.get("setup"),
            "version": rt.get("version"), "platform": rt.get("platform"),
            "arch": rt.get("arch"),
            "cdp_url": rt.get("cdp_url") if _online(rt) else None,
            "last_seen": rt.get("last_seen"),
            "seconds_ago": (max(0, int(time.time() - float(rt["last_seen"])))
                            if rt.get("last_seen") else None),
            "user": _primary(), "paired_at": None,
            "owned": True,
            **_update_fields(rt, latest_app_version(rt.get("platform"),
                                                    rt.get("arch"))),
            **_command_fields(rt),
        })
    return out


def find_device(requester: str | None, ref: str | None) -> dict[str, Any] | None:
    """Resolve a device REFERENCE among the devices this requester may use.

    ``ref`` is a device_id, or a label — exact (case-insensitive) first, then
    a unique substring, so "mini" finds "the super admin's Mac mini" from a CLI or an app
    record. An ambiguous substring resolves to nothing: picking one of two
    matches is the guessing this whole path exists to stop.

    Returns the ``visible_devices`` entry (presence merged, so the caller can
    tell "no such device" from "that device's bridge is down") or None.
    """
    return match_device(visible_devices(requester), ref) if (ref or "").strip() else None


def match_device(devs: list[dict[str, Any]], ref: str | None) -> dict[str, Any] | None:
    """``find_device`` on a list somebody already has (tools/app_run.py in a turn)."""
    key = (ref or "").strip()
    if not key:
        return None
    for d in devs:
        if d.get("device_id") == key:
            return d
    low = key.lower()
    exact = [d for d in devs if (d.get("label") or "").strip().lower() == low]
    if len(exact) == 1:
        return exact[0]
    part = [d for d in devs if low in (d.get("label") or "").lower()]
    return part[0] if len(part) == 1 else None


def pinned_waitable(d: dict[str, Any] | None) -> bool:
    """Is this ``find_device``/``visible_devices`` entry one a PINNED run
    should wait for: found, carrying a tunnel, not ready, and quiet (heard
    from within DEVICE_TTL_SECS but silent past DEVICE_LIVE_SECS)? Cheap,
    no I/O — callers on the event loop use it to decide whether to hand the
    wait to a thread instead of refusing."""
    return bool(d) and not d.get("bridge_ready", True) \
        and bool(d.get("cdp_url")) and bool(d.get("quiet"))


def wait_for_pinned(requester: str | None, d: dict[str, Any] | None,
                    wait_secs: float) -> dict[str, Any] | None:
    """The public form of the pinned wait, for a caller that already holds
    the device entry (the browser pane's "Runs on" pick). Blocks — never
    call it on the event loop. Polls by the entry's own device_id, so it
    can only ever return THAT device (or None if it vanished)."""
    if not d or not d.get("device_id"):
        return d
    who = _who_or_refuse("devices.wait_for_pinned", requester)
    if who is None:
        return d  # nobody to wait for: no wait, and no one else's device
    return _wait_for_pinned(who, str(d["device_id"]), d, float(wait_secs or 0))


def _wait_for_pinned(who: str, device_id: str, d: dict[str, Any] | None,
                     wait_secs: float) -> dict[str, Any] | None:
    """Poll a QUIET pinned device until it is bridge_ready or ``wait_secs``
    runs out. Returns the freshest ``find_device`` entry (possibly still not
    ready). Waits only for a device that is found, carries a tunnel and is
    quiet; anything else is returned untouched, immediately."""
    if wait_secs <= 0 or not pinned_waitable(d):
        return d
    label = d.get("label") or device_id
    start = time.monotonic()
    deadline = start + wait_secs
    log.info("devices: pinned device %r is quiet (last beat %ss ago) — "
             "waiting up to %ss for a heartbeat", label,
             d.get("seconds_ago"), int(wait_secs))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(PINNED_WAIT_POLL_SECS, remaining))
        try:
            fresh = find_device(who, device_id)
        except Exception:  # noqa: BLE001 — keep the last good view
            log.warning("devices: re-poll of %r failed", label, exc_info=True)
            continue
        if not fresh:
            # Unpaired / revoked mid-wait: stop, never substitute.
            log.info("devices: pinned device %r vanished after %.0fs of waiting",
                     label, time.monotonic() - start)
            return None
        d = fresh
        if d.get("bridge_ready") and d.get("cdp_url"):
            log.info("devices: pinned device %r came back after %.0fs",
                     label, time.monotonic() - start)
            return d
    log.info("devices: pinned device %r still not ready after %.0fs — giving up",
             label, time.monotonic() - start)
    return d


def runtime_for(requester: str | None,
                device_id: str | None = None,
                wait_secs: float = 0.0) -> dict[str, Any] | None:
    """THE device a browser run may use for this requester — and whether it
    is theirs. None = no device this person owns or was granted (never
    someone else's box). ``requester`` None is REFUSED (None), never the
    primary user's machine, unless NEO_PRINCIPAL_FAILOPEN=1.

    ``device_id`` PINS the run to one machine (a device_id or a label — see
    ``find_device``). A pinned device that this requester cannot see, or whose
    bridge is down, returns None; it NEVER degrades to another box. That
    refusal is the point: a browser_session app's logged-in session lives in
    one machine's Chrome profile, so running it elsewhere does not produce a
    worse answer, it produces a wrong one ("not signed in") while looking like
    the app is broken.

    ``is_owner`` decides what the run may touch on that device: the owner's
    own logged-in Chrome profile IS their session; a person the device was
    SHARED with gets the machine (its connection, its Chrome) and
    nothing else — their run opens an isolated context carrying only THEIR
    saved session. Sharing a device never lends the owner's logins: the run
    carries the borrower's own connections and permissions only."""
    who = _who_or_refuse("devices.runtime_for", requester)
    if who is None:
        return None
    if device_id:
        d = _wait_for_pinned(who, device_id, find_device(who, device_id),
                             float(wait_secs or 0))
    else:
        d = pick_device(who)
    if not d or not d.get("cdp_url") or not d.get("bridge_ready", True):
        return None
    try:  # the owner turned "Browser control" off for this device
        from neo.core import device_control
        if not device_control.allowed(str(d.get("device_id") or ""), "browser"):
            return None
    except Exception:  # noqa: BLE001 — fail OPEN to today's behaviour
        log.warning("device permission check failed", exc_info=True)
    owner = _canon(d.get("owner_email") or d.get("user")) or _primary()
    return {
        "device_id": d.get("device_id"), "label": d.get("label"),
        "cdp_url": d.get("cdp_url"), "owner_email": owner,
        "requester": who, "is_owner": owner == who,
        # Was this THE device someone asked for, or the one we picked? The
        # caller logs it, so a run's record says which machine it used and why.
        "pinned": bool(device_id),
    }


# --- the requester's remembered browser device -------------------------------
#
# "Auto" used to mean pick_device(): whichever bridge heartbeated last,
# so reloading a pane could land it on another device. An explicit pick is now written down HERE —
# server-side, per requester and per task — so a reload on any tab or device
# resumes where they chose, never on a guess.

def _picks_conn() -> sqlite3.Connection:
    conn = _conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS browser_device_picks ("
        " email TEXT NOT NULL,"
        " task INTEGER NOT NULL DEFAULT 0,"
        " device_id TEXT NOT NULL,"
        " picked_at INTEGER,"
        " PRIMARY KEY (email, task))"
    )
    return conn


def remember_pick(requester: str | None, device_id: str | None,
                  task: int | None = None, *, default: bool = True) -> bool:
    """Record a runtime pick ("vps" for the server browser) as this task's
    device and — when ``default`` (an EXPLICIT pick by the person) — as the
    requester's default for tasks that have none. Best-effort, never raises."""
    who = _canon(requester)
    dev = (device_id or "").strip()
    if not who or not dev:
        return False
    try:
        conn = _picks_conn()
        try:
            now = int(time.time())
            slots = ({0} if default else set()) | ({int(task)} if task else set())
            for t in slots:
                conn.execute(
                    "INSERT INTO browser_device_picks (email, task, device_id, picked_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(email, task) DO UPDATE SET"
                    " device_id=excluded.device_id, picked_at=excluded.picked_at",
                    (who, t, dev, now))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001 — a lost pick must not fail the session
        log.warning("remember_pick failed for %s", who, exc_info=True)
        return False


def remembered_pick(requester: str | None, task: int | None = None) -> str | None:
    """This task's pick, else the requester's last pick, else None."""
    who = _canon(requester)
    if not who:
        return None
    try:
        conn = _picks_conn()
        try:
            for t in ([int(task)] if task else []) + [0]:
                row = conn.execute(
                    "SELECT device_id FROM browser_device_picks WHERE email=? AND task=?",
                    (who, t)).fetchone()
                if row and row[0]:
                    return str(row[0])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        log.warning("remembered_pick failed for %s", who, exc_info=True)
    return None


# --- where the requester last SIGNED IN to a platform -----------------------
#
# A connect card on "Auto" must open on the device that holds the sign-in, not
# on a global default picked in an unrelated task. A successful save/capture writes the device
# down HERE, per (requester, platform), and Auto for that platform's sign-in
# prefers it over the global default. Per requester, never org-wide: one
# person's sign-in device is never a hint about anyone else's.

def _signin_conn() -> sqlite3.Connection:
    conn = _conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS browser_signin_devices ("
        " email TEXT NOT NULL,"
        " platform TEXT NOT NULL,"
        " device_id TEXT NOT NULL,"
        " signed_in_at INTEGER,"
        " PRIMARY KEY (email, platform))"
    )
    return conn


def remember_signin(requester: str | None, platform: str | None,
                    device_id: str | None) -> bool:
    """Record that ``requester`` just signed in to ``platform`` on
    ``device_id``. Best-effort, never raises."""
    who = _canon(requester)
    plat = (platform or "").strip()
    dev = (device_id or "").strip()
    if not who or not plat or not dev or dev == "vps":
        return False
    try:
        conn = _signin_conn()
        try:
            conn.execute(
                "INSERT INTO browser_signin_devices (email, platform, device_id, signed_in_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(email, platform) DO UPDATE SET"
                " device_id=excluded.device_id, signed_in_at=excluded.signed_in_at",
                (who, plat, dev, int(time.time())))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001 — a lost record must not fail the save
        log.warning("remember_signin failed for %s/%s", who, plat, exc_info=True)
        return False


def signin_device(requester: str | None, platform: str | None) -> str | None:
    """The device_id ``requester`` last signed in to ``platform`` on, or None."""
    who = _canon(requester)
    plat = (platform or "").strip()
    if not who or not plat:
        return None
    try:
        conn = _signin_conn()
        try:
            row = conn.execute(
                "SELECT device_id FROM browser_signin_devices WHERE email=? AND platform=?",
                (who, plat)).fetchone()
        finally:
            conn.close()
        return str(row[0]) if row and row[0] else None
    except Exception:  # noqa: BLE001
        log.warning("signin_device failed for %s/%s", who, plat, exc_info=True)
        return None


def pick_device(requester: str | None) -> dict[str, Any] | None:
    """The freshest ONLINE device the requester owns/was granted, or None.
    None means: no device available — register your own or ask the owner to
    share one. NEVER another person's box."""
    # bridge_ready, NOT online: since presence beats exist, "online" can mean
    # a paired app whose tunnel is down, and handing that back would dispatch
    # a run at a dead CDP endpoint.
    candidates = [d for d in visible_devices(requester) if d["bridge_ready"]]
    if not candidates:
        return None
    return max(candidates, key=lambda d: float(d.get("last_seen") or 0))
