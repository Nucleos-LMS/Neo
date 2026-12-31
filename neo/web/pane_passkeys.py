"""Neo-held passkeys for session browsers.

Avery: "Microsoft is defaulting to passkey only, which is preventing Neo from
signing in in the browser. Is Neo able to register a passkey that it can
supply?"

Yes: Chrome's DevTools protocol has a VIRTUAL AUTHENTICATOR (the ``WebAuthn``
domain). With one attached to a tab, ``navigator.credentials.create/get`` in
that tab are answered by an in-browser software authenticator whose keys we
can read (``WebAuthn.getCredentials``) and load (``WebAuthn.addCredential``).
Both pane runtimes are Playwright pages (the server browser, and the desktop
bridge Chrome via ``connect_over_cdp``), so ``context.new_cdp_session(page)``
reaches either one; ``browser_session._attach`` already opens that session
and enables ``WebAuthn`` (to kill native passkey dialogs). This module hangs
off that same session, with ONE hook call from there.

Two flows:

REGISTER (``passkey_register``): explicit, never automatic. Arms a virtual
authenticator in the pane's tab for ``REGISTER_TTL``. The human runs the
site's own "add a passkey" flow in the pane (their own MFA step-up included:
Neo never bypasses it); the page's ``create()`` is answered by the virtual
authenticator; we read the new credential back and offer it on the pane's
existing save bar ("Neo passkey - <rpId>": Save / Never / Not now). Only
Save writes it, to the REQUESTER's vault, as a ``kind=passkey`` entry.

USE: a passkey is installed into a tab only when BOTH
  1. the run may use it: the step named that exact entry (``passkey_use`` /
     pane_pilot ``vault_entry_id``) or the OWNER turned on "let Neo use
     automatically" for it (``auto_use``, human-only switch), and the entry
     is the requester's OWN (never shared, never another requester's); and
  2. a frame of the tab is on a host the RP ID covers (``rp_in_scope``: the
     RP ID itself or a subdomain of it, the WebAuthn rule). Navigating
     anywhere else removes it again (and with no credential left and no
     registration armed, the authenticator itself), so a foreign site never
     sees an authenticator, and on the desktop bridge the human's own
     passkeys keep working everywhere else.
The signature counter is written back to the vault after every use
(``credentialAsserted``) and when a credential is removed. It only moves
forward.

The private key never leaves this process except into the browser's
authenticator over CDP. It is never logged, never in a socket message, never
in an /act response, never returned by the vault's reveal route.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import Any, Callable
from urllib.parse import urlparse

log = logging.getLogger("neo.pane_passkeys")

ACTIONS = ("passkey_register", "passkey_use", "passkey_stop", "passkey_status")
REGISTER_TTL = 10 * 60
_POLL_S = 1.5

AUTHENTICATOR_OPTIONS = {
    "protocol": "ctap2",
    "ctap2Version": "ctap2_1",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


def _host(url: str) -> str:
    try:
        u = urlparse(url or "")
    except ValueError:
        return ""
    if u.scheme not in ("http", "https"):
        return ""
    return (u.hostname or "").strip(".").lower()


def rp_in_scope(host: str, rp_id: str) -> bool:
    """True when a page on ``host`` may exercise a credential for ``rp_id``:
    the host IS the RP ID or a subdomain of it (WebAuthn's own rule). This is
    THE scoping guard: nothing else decides where a passkey is installed."""
    h = (host or "").strip(".").lower()
    rp = (rp_id or "").strip(".").lower()
    if not h or not rp:
        return False
    return h == rp or h.endswith("." + rp)


# (task, requester) -> the manager of the tab that session shows NOW.
_CURRENT: dict[tuple[int, str], "PasskeyManager"] = {}
# page -> its manager, so a re-attach of the same tab hands state over.
_BY_PAGE: "weakref.WeakKeyDictionary[Any, PasskeyManager]" = weakref.WeakKeyDictionary()


class PasskeyManager:
    """The virtual authenticator of ONE tab, through ONE CDP session."""

    def __init__(self, cdp: Any, page: Any, *, requester: str,
                 owner_is_primary: bool = False, cred_watch: Any = None,
                 vault_mod: Any = None) -> None:
        self.cdp = cdp
        self.page = page
        self.requester = (requester or "").strip().lower()
        self._primary = owner_is_primary
        self._watch = cred_watch
        self._vault = vault_mod
        self.auth_id: str | None = None
        # entry id -> credential id (base64) currently in the authenticator
        self.installed: dict[str, str] = {}
        # entry ids this session was told to use (passkey_use / pilot)
        self.allowed: set[str] = set()
        self.register_until = 0.0
        self._known_cids: set[str] = set()   # offered or installed
        self._lock = asyncio.Lock()
        self._poll: asyncio.Task | None = None
        self._closed = False
        self._own_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])

    # -- vault ---------------------------------------------------------------
    def _v(self):
        if self._vault is None:
            from neo.core import vault as _v
            self._vault = _v
        return self._vault

    def _own_passkeys(self) -> list[dict[str, Any]]:
        """The requester's OWN passkey entries (redacted). Owner-strict: a
        passkey is never legacy-owned and never used through a share.
        Cached ~3s: every navigation asks, and the store is one decrypt."""
        at, rows = self._own_cache
        if time.time() - at < 3.0:
            return rows
        rows = self._load_own()
        self._own_cache = (time.time(), rows)
        return rows

    def invalidate(self) -> None:
        self._own_cache = (0.0, [])

    def _load_own(self) -> list[dict[str, Any]]:
        v = self._v()
        try:
            if not self.requester or not v.is_provisioned():
                return []
            rows = v.list_entries(kind="passkey", owner=self.requester,
                                  owner_is_primary=False)
        except Exception:  # noqa: BLE001
            return []
        return [e for e in rows
                if (e.get("owner") or "").strip().lower() == self.requester]

    def usable(self) -> list[dict[str, Any]]:
        """Entries this run may install: allowed by name, or auto_use."""
        return [e for e in self._own_passkeys()
                if str(e.get("id")) in self.allowed or e.get("auto_use")]

    # -- CDP -------------------------------------------------------------------
    async def _send(self, method: str, params: dict | None = None) -> dict:
        return await self.cdp.send(method, params or {})

    async def _ensure_auth(self) -> str:
        if self.auth_id:
            return self.auth_id
        try:
            await self._send("WebAuthn.enable", {"enableUI": False})
        except Exception:  # noqa: BLE001 — already enabled on this session
            pass
        try:
            res = await self._send("WebAuthn.addVirtualAuthenticator",
                                   {"options": AUTHENTICATOR_OPTIONS})
        except Exception:  # noqa: BLE001 — an older Chrome without ctap2_1
            opts = {k: v for k, v in AUTHENTICATOR_OPTIONS.items() if k != "ctap2Version"}
            res = await self._send("WebAuthn.addVirtualAuthenticator", {"options": opts})
        self.auth_id = str(res.get("authenticatorId") or "")
        log.info("passkey authenticator on (requester=%s)", self.requester)
        return self.auth_id

    async def _credentials(self) -> list[dict[str, Any]]:
        if not self.auth_id:
            return []
        try:
            res = await self._send("WebAuthn.getCredentials",
                                   {"authenticatorId": self.auth_id})
        except Exception:  # noqa: BLE001
            return []
        return list(res.get("credentials") or [])

    def _entry_for_cid(self, cid: str) -> str | None:
        for eid, c in self.installed.items():
            if c == cid:
                return eid
        return None

    def _persist_count(self, cid: str, count: Any) -> None:
        eid = self._entry_for_cid(cid)
        if eid is None:
            return
        try:
            self._v().set_passkey_sign_count(eid, int(count or 0))
        except Exception:  # noqa: BLE001
            log.warning("passkey sign count not saved (entry %s)", eid)

    async def _sync_counts(self) -> None:
        for c in await self._credentials():
            self._persist_count(str(c.get("credentialId") or ""), c.get("signCount"))

    async def _install(self, entry_id: str, rp_id: str) -> bool:
        await self._ensure_auth()
        try:
            full = self._v().reveal(entry_id)
        except Exception:  # noqa: BLE001
            return False
        try:
            if full.get("kind") != "passkey" or full.get("rp_id") != rp_id or (
                    (full.get("owner") or "").strip().lower() != self.requester):
                return False
            cid = str(full.get("credential_id") or "")
            if cid in {str(c.get("credentialId") or "") for c in await self._credentials()}:
                self.installed[entry_id] = cid       # the authenticator made it
                self._known_cids.add(cid)
                return True
            await self._send("WebAuthn.addCredential", {
                "authenticatorId": self.auth_id,
                "credential": {
                    "credentialId": cid,
                    "isResidentCredential": True,
                    "rpId": full["rp_id"],
                    "privateKey": full.get("private_key") or "",
                    "userHandle": full.get("user_handle") or "",
                    "signCount": int(full.get("sign_count") or 0),
                },
            })
            self.installed[entry_id] = cid
            self._known_cids.add(cid)
            log.info("passkey installed: entry %s rp=%s", entry_id, rp_id)  # ids only
            return True
        except Exception as e:  # noqa: BLE001 — never echo the credential
            log.warning("passkey install failed: entry %s (%s)", entry_id, type(e).__name__)
            return False
        finally:
            full = {}  # noqa: F841 — drop the plaintext

    async def _uninstall(self, entry_id: str) -> None:
        cid = self.installed.pop(entry_id, None)
        if cid is None or not self.auth_id:
            return
        for c in await self._credentials():
            if str(c.get("credentialId") or "") == cid:
                try:
                    self._v().set_passkey_sign_count(entry_id, int(c.get("signCount") or 0))
                except Exception:  # noqa: BLE001
                    pass
        try:
            await self._send("WebAuthn.removeCredential",
                             {"authenticatorId": self.auth_id, "credentialId": cid})
        except Exception:  # noqa: BLE001
            pass
        log.info("passkey removed: entry %s", entry_id)

    async def _drop_auth(self) -> None:
        if not self.auth_id:
            return
        aid, self.auth_id = self.auth_id, None
        try:
            await self._send("WebAuthn.removeVirtualAuthenticator", {"authenticatorId": aid})
        except Exception:  # noqa: BLE001
            pass
        log.info("passkey authenticator off (requester=%s)", self.requester)

    # -- the decision ------------------------------------------------------------
    def _hosts(self, url: str | None = None) -> set[str]:
        hosts = {_host(url or "")}
        try:
            for f in list(getattr(self.page, "frames", []) or []):
                hosts.add(_host(getattr(f, "url", "") or ""))
        except Exception:  # noqa: BLE001
            pass
        hosts.discard("")
        return hosts

    def registering(self) -> bool:
        return time.time() < self.register_until

    async def sync(self, url: str | None = None) -> dict[str, Any]:
        """Make the authenticator match where the tab is: install each usable
        passkey whose RP ID covers a host in the tab, remove the rest, and
        drop the authenticator when nothing is installed and no registration
        is armed. Returns a secret-free summary."""
        if self._closed:
            return {"installed": [], "registering": False}
        async with self._lock:
            hosts = self._hosts(url)
            want = {str(e["id"]): e["rp_id"] for e in self.usable()
                    if any(rp_in_scope(h, e.get("rp_id") or "") for h in hosts)}
            for eid in [e for e in self.installed if e not in want]:
                await self._uninstall(eid)
            for eid, rp in want.items():
                if eid not in self.installed:
                    await self._install(eid, rp)
            if self.installed:
                await self._sync_counts()
            elif not self.registering():
                await self._drop_auth()
            return self.status()

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"installed": sorted(self.installed),
                               "registering": self.registering(),
                               "authenticator": bool(self.auth_id)}
        if self.registering():
            out["register_expires_in"] = int(self.register_until - time.time())
        return out

    # -- register ------------------------------------------------------------------
    async def arm_register(self, ttl: float = REGISTER_TTL) -> dict[str, Any]:
        self.register_until = time.time() + max(30.0, min(float(ttl or REGISTER_TTL),
                                                          float(REGISTER_TTL)))
        async with self._lock:
            await self._ensure_auth()
            for c in await self._credentials():
                self._known_cids.add(str(c.get("credentialId") or ""))
        if self._poll is None or self._poll.done():
            self._poll = asyncio.create_task(self._poll_loop())
        log.info("passkey register armed (requester=%s)", self.requester)
        return self.status()

    async def stop(self) -> dict[str, Any]:
        self.register_until = 0.0
        self.allowed.clear()
        return await self.sync()

    async def check_new(self) -> list[dict]:
        """Offer every credential the authenticator holds that we neither
        installed nor offered before: the page just created it."""
        offers = []
        async with self._lock:
            creds = await self._credentials()
        for c in creds:
            cid = str(c.get("credentialId") or "")
            if not cid or cid in self._known_cids:
                continue
            self._known_cids.add(cid)
            log.info("passkey created in pane: rp=%s", c.get("rpId"))
            if self._watch is not None:
                try:
                    o = await self._watch.offer_passkey(c)
                    if o:
                        offers.append(o)
                except Exception:  # noqa: BLE001
                    log.warning("passkey offer failed")
        return offers

    async def _poll_loop(self) -> None:
        # The credentialAdded event is the fast path; this covers a Chrome
        # without it, and ends when the registration window closes.
        try:
            while not self._closed and self.registering():
                await asyncio.sleep(_POLL_S)
                await self.check_new()
            if not self._closed:
                await self.sync()
        except Exception:  # noqa: BLE001
            pass

    async def note_saved(self, entry_id: str, cid: str) -> None:
        """The human saved a passkey this tab created: it is theirs and this
        session may use it (they are watching the pane that made it)."""
        self.allowed.add(str(entry_id))
        self.invalidate()
        if cid:
            self.installed[str(entry_id)] = cid
            self._known_cids.add(cid)

    # -- events ----------------------------------------------------------------------
    def _on_asserted(self, params: dict) -> None:
        cred = (params or {}).get("credential") or {}
        self._persist_count(str(cred.get("credentialId") or ""), cred.get("signCount"))

    def _on_added(self, params: dict) -> None:
        if self.registering():
            asyncio.ensure_future(self.check_new())

    def _on_request(self, request: Any) -> None:
        # A navigation REQUEST fires before the new document can call
        # credentials.get(): install ahead of the page, not after it.
        try:
            if request.is_navigation_request():
                asyncio.ensure_future(self.sync(request.url))
        except Exception:  # noqa: BLE001
            pass

    def _on_nav(self, frame: Any) -> None:
        asyncio.ensure_future(self.sync(getattr(frame, "url", "") or ""))

    def wire(self) -> None:
        try:
            self.cdp.on("WebAuthn.credentialAsserted", self._on_asserted)
            self.cdp.on("WebAuthn.credentialAdded", self._on_added)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.page.on("request", self._on_request)
            self.page.on("framenavigated", self._on_nav)
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        if self._closed:
            return
        try:
            await self._sync_counts()
        except Exception:  # noqa: BLE001
            pass
        self._closed = True
        try:
            self.page.remove_listener("request", self._on_request)
            self.page.remove_listener("framenavigated", self._on_nav)
        except Exception:  # noqa: BLE001
            pass
        for eid in list(self.installed):
            await self._uninstall(eid)
        await self._drop_auth()


# ---------------------------------------------------------------------------
# The ONE hook browser_session._attach calls (after WebAuthn.enable).
# ---------------------------------------------------------------------------


async def attach(cdp: Any, page: Any, *, task_number: int, requester: str,
                 owner_is_primary: bool = False, cred_watch: Any = None,
                 vault_mod: Any = None) -> PasskeyManager | None:
    """Give this tab's CDP session a passkey manager. A re-attach of the
    same tab (park / reconnect / tab switch back) carries the session's
    permissions and an armed registration over to the new CDP session."""
    if not requester:
        return None
    prev = None
    try:
        prev = _BY_PAGE.get(page)
    except TypeError:
        pass
    m = PasskeyManager(cdp, page, requester=requester, owner_is_primary=owner_is_primary,
                       cred_watch=cred_watch, vault_mod=vault_mod)
    if prev is not None and prev.requester == m.requester:
        m.allowed = set(prev.allowed)
        m.register_until = prev.register_until
        try:
            await prev.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        _BY_PAGE[page] = m
    except TypeError:
        pass
    m.wire()
    if cred_watch is not None:
        try:
            cred_watch.on_passkey_saved = m.note_saved
        except Exception:  # noqa: BLE001
            pass
    _CURRENT[(int(task_number), m.requester)] = m
    try:
        page.on("close", lambda *_: _forget(int(task_number), m))
    except Exception:  # noqa: BLE001
        pass
    if m.registering():
        await m.arm_register(m.register_until - time.time())
    try:
        await m.sync(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        pass
    return m


def _forget(task_number: int, m: PasskeyManager) -> None:
    m._closed = True
    key = (int(task_number), m.requester)
    if _CURRENT.get(key) is m:
        _CURRENT.pop(key, None)


def current(task_number: int, requester: str) -> PasskeyManager | None:
    return _CURRENT.get((int(task_number), (requester or "").strip().lower()))


# ---------------------------------------------------------------------------
# Who may use which entry: the gate for /act passkey_use and pane_pilot.
# ---------------------------------------------------------------------------


def resolve_own_passkey(requester: str, entry_id: str, *, vault_mod: Any = None,
                        is_guest: bool = False) -> tuple[dict | None, str | None]:
    """(redacted entry, None) when ``entry_id`` is a passkey the requester
    OWNS; (None, reason) otherwise. Shared entries do not count: a passkey
    signs in AS its owner."""
    if is_guest:
        return None, "guest_no_vault"
    if vault_mod is None:
        from neo.core import vault as vault_mod  # noqa: WPS433
    if not vault_mod.is_provisioned():
        return None, "vault_not_provisioned"
    who = (requester or "").strip().lower()
    e = vault_mod.get_entry_safe(str(entry_id or "").strip()) if entry_id else None
    if not e or not who or (e.get("owner") or "").strip().lower() != who:
        return None, "no_entry"
    if (e.get("kind") or "") != "passkey":
        return None, "not_a_passkey"
    return e, None


def is_passkey_entry(entry_id: str, *, vault_mod: Any = None) -> bool:
    try:
        if vault_mod is None:
            from neo.core import vault as vault_mod  # noqa: WPS433
        e = vault_mod.get_entry_safe(str(entry_id or "").strip())
        return bool(e) and (e.get("kind") or "") == "passkey"
    except Exception:  # noqa: BLE001
        return False


async def use_entry(task_number: int, requester: str, entry_id: str) -> tuple[int, dict]:
    """Allow ONE named entry in the requester's live tab and sync now."""
    m = current(task_number, requester)
    if m is None:
        return 409, {"ok": False, "error": "no_pane"}
    m.allowed.add(str(entry_id))
    m.invalidate()
    st = await m.sync()
    return 200, {"ok": True, **st}


def pilot_goal(goal: str, entry: dict[str, Any]) -> str:
    rp = entry.get("rp_id") or ""
    hint = (f" [A Neo passkey for {rp} is installed in this browser. When the site "
            f"offers it, choose 'Sign in with a passkey' / 'Face, fingerprint, PIN or "
            f"security key' / 'Use a passkey'; the browser answers by itself with no "
            f"prompt. Do not type a password.]")
    return (str(goal or "Sign in") + hint)[:900]


async def route_act(task_number: int, requester: str, body: dict[str, Any], *,
                    is_guest: bool = False) -> tuple[int, dict[str, Any]]:
    """/api/browser-pane/<n>/act for the passkey_* actions. Answers carry
    ids and booleans only."""
    action = body.get("action")
    if is_guest:
        return 403, {"ok": False, "error": "guest_no_vault"}
    if action == "passkey_use":
        entry, why = resolve_own_passkey(requester, str(body.get("entry_id") or ""))
        if entry is None:
            return (404 if why in ("no_entry", "not_a_passkey") else 503), {"ok": False, "error": why}
        log.info("pane passkey_use: entry %s task %s by %s", entry["id"], task_number,
                 requester)  # ids only
        code, out = await use_entry(task_number, requester, str(entry["id"]))
        if code == 200:
            out["rp_id"] = entry.get("rp_id")
            out["in_scope"] = str(entry["id"]) in out.get("installed", [])
        return code, out
    m = current(task_number, requester)
    if m is None:
        return 409, {"ok": False, "error": "no_pane"}
    if action == "passkey_register":
        log.info("pane passkey_register: task %s by %s", task_number, requester)
        st = await m.arm_register(float(body.get("ttl") or REGISTER_TTL))
        return 200, {"ok": True, **st,
                     "next": "Open the site's 'add a passkey' page in this pane and "
                             "complete it (your own MFA first). Neo's authenticator "
                             "answers; a Save bar then offers to keep it."}
    if action == "passkey_stop":
        return 200, {"ok": True, **(await m.stop())}
    return 200, {"ok": True, **m.status()}
