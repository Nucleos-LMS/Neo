"""Neo credential vault — encrypted-at-rest store for logins + cards.

Purpose
=======
Give Neo a way to USE credentials (website logins, credit cards) inside
browser automations WITHOUT the plaintext ever reaching the language model.
The model only ever sees a REDACTED view (labels, usernames, card last-4);
the actual secret is decrypted inside the automation layer and typed
straight into the page. See ``fill_login`` / ``fill_card``.

Security model (do NOT weaken)
==============================
1. ENCRYPTED AT REST. The whole store is a single Fernet-encrypted blob
   (``vault_store.enc``). On disk it is opaque ciphertext. The symmetric
   key lives in a SEPARATE file (``vault_master.key``, 0600) so the DB and
   the key are never colocated in one artifact.

2. FLAG-GATED, like every other Neo integration. ``vault_enabled.flag``
   plus the key file must both exist or every call raises ``VaultDisabled``.
   PROVISIONING (creating the key + flag) is done ONCE by the super admin from a
   terminal via ``python3 -m neo.core.vault init`` — NEVER from a Slack/web
   session. This mirrors facebook_marketplace's ``capture_session``.

3. SECRETS ENTER THROUGH A HUMAN CHANNEL. Passwords and card numbers are
   added via the web app ``/vault`` UI (browser -> server) or the terminal
   CLI here — NOT by typing them into a Neo chat, where the model would
   see them. ``add_entry`` is the write path; the model may CALL it with
   values a human supplied through the UI, but must never ask the user to
   paste a secret into chat.

4. MODEL-SAFE READS ONLY. ``list_entries`` / ``get_entry_safe`` return a
   redacted view — never a password, full PAN, or CVV. ``reveal`` returns
   plaintext and must never be returned to the model, logged, or surfaced
   in a reply. Exactly TWO sanctioned consumers exist: (a) the browser
   automation layer (``fill_login`` / ``fill_card``), and (b) the owner's
   own authenticated browser via the ``/api/vault`` reveal route — a pure
   server→browser hop (the password-manager "eye"), which the model is
   never in the loop of.

5. PER-USER OWNERSHIP. Every entry records the email of the person who
   stored it; the web routes only ever list/reveal/edit YOUR OWN entries.
   Legacy entries written before ownership existed have no owner and are
   treated as the PRIMARY user's (same rule as legacy NULL-owner tasks).
"""
from __future__ import annotations

from neo.core.paths import venv_cmd as _venv_cmd  # noqa: E402

import json
import base64
import hashlib
import hmac
import os
import stat
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from neo.core import paths


# ---------------------------------------------------------------------------
# Paths / flag gate (mirrors facebook_marketplace.py / clickup.py)
# ---------------------------------------------------------------------------


def _creds_dir() -> Path:
    """Credentials dir, honoring the test-only env override."""
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


KEY_FILENAME = "vault_master.key"
FLAG_FILENAME = "vault_enabled.flag"
STORE_FILENAME = "vault_store.enc"

# Entry kinds we understand.
KIND_LOGIN = "login"
KIND_CARD = "card"
KIND_NOTE = "note"
KINDS = (KIND_LOGIN, KIND_CARD, KIND_NOTE)
# A WebAuthn credential Neo's virtual authenticator holds. NOT in
# KINDS on purpose: ``add_entry`` (and so POST /api/vault) can never create
# one from client-supplied bytes. The only write path is ``add_passkey``,
# fed by the pane's virtual authenticator after a real registration.
KIND_PASSKEY = "passkey"

# Fields that are SECRET — never returned by the redacted read path.
_SECRET_FIELDS = frozenset({"password", "card_number", "cvv", "note", "totp_secret",
                            "private_key"})
# Fields that never leave the server at ALL — not even through the owner's
# own reveal (the eye). A passkey's private key is only ever handed to a
# browser's virtual authenticator over CDP, by neo.web.pane_passkeys.
SERVER_ONLY_FIELDS = frozenset({"private_key", "user_handle", "credential_id"})


def _key_file() -> Path:
    return _creds_dir() / KEY_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


SETUP_BIN = Path("/usr/local/bin/neo-setup")


def setup_command() -> str:
    """The command that turns the vault on, as somebody can really type it on
    this server: the installer's own (right user, right folder, right Python),
    or for a source checkout the full spelling of the same step."""
    if SETUP_BIN.exists():
        return "sudo neo-setup vault"
    from neo.core.paths import deployed_path  # noqa: WPS433
    return f"cd {deployed_path()} && {_venv_cmd('python')} -m neo.core.vault init"


def _store_file() -> Path:
    return _creds_dir() / STORE_FILENAME


class VaultDisabled(RuntimeError):
    """Raised when the flag or master key is missing (vault not provisioned)."""


class VaultError(RuntimeError):
    """Raised on tamper / decryption failure / bad entry id."""


# ---------------------------------------------------------------------------
# Crypto core
# ---------------------------------------------------------------------------


def _fernet():
    try:
        from cryptography.fernet import Fernet  # noqa: WPS433
    except ImportError as e:  # pragma: no cover - cryptography is a hard dep
        raise VaultError(
            "cryptography isn't installed in Neo's venv: "
            + _venv_cmd("pip") + " install cryptography"
        ) from e
    flag = _flag_file()
    key = _key_file()
    if not flag.exists():
        raise VaultDisabled(
            f"vault_enabled.flag missing at {flag} — the credential vault is "
            f"not authorized. Turn it on from a terminal on the server: "
            f"{setup_command()}"
        )
    if not key.exists():
        raise VaultDisabled(
            f"vault_master.key missing at {key} — run "
            f"{setup_command()} (terminal only)."
        )
    return Fernet(key.read_bytes().strip())


def _load_store() -> list[dict[str, Any]]:
    """Decrypt + parse the entry list. Empty list if the store file is absent."""
    f = _fernet()
    path = _store_file()
    if not path.exists():
        return []
    try:
        raw = f.decrypt(path.read_bytes())
    except Exception as e:  # InvalidToken etc.
        raise VaultError(
            f"vault store at {path} failed to decrypt — wrong master key or "
            f"tampered file."
        ) from e
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise VaultError("vault store is corrupt (expected a JSON list).")
    return data


def _save_store(entries: list[dict[str, Any]]) -> None:
    """Encrypt + atomically write the entry list, key-file perms enforced."""
    f = _fernet()
    blob = f.encrypt(json.dumps(entries, separators=(",", ":")).encode("utf-8"))
    path = _store_file()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(blob)
    # 0640, not 0600: root-run writers (the web app's secret-card save) must leave
    # the store readable by the service user that actually consumes it.
    # 0600 also zeroes the ACL mask on this dir, making its read ACL
    # ineffective (card save "worked", automation couldn't read).
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)  # 0640
    os.replace(tmp, path)
    service_user = paths.service_user()
    try:
        import shutil  # noqa: WPS433
        shutil.chown(str(path), user=service_user, group=service_user)
    except (LookupError, PermissionError, OSError):
        pass  # non-root writer (tests) — file already belongs to the caller


def hand_over(old: str) -> None:
    """The main owner is about to change. Entries without an owner count as
    the main owner's: ``old``'s own get their name, and the secrets this
    server itself runs on are left without one, so they are always with
    whoever is main owner. Safe to run twice."""
    from neo.core.app_secrets import is_system_label
    if not is_provisioned():
        return
    old = old.strip().lower()
    entries, changed = _load_store(), False
    for e in entries:
        who = (e.get("owner") or "").strip().lower()
        if who not in ("", old):
            continue
        to = "" if is_system_label(e.get("label")) else old
        if who != to:
            e["owner"], changed = to, True
    if changed:
        _save_store(entries)


def disown(entry_id: str) -> None:
    """Leave an entry to the main owner (see ``owned_by``)."""
    entries = _load_store()
    for e in entries:
        if str(e.get("id")) == str(entry_id):
            e["owner"] = ""
            _save_store(entries)
            return


def _next_id(entries: list[dict[str, Any]]) -> str:
    n = 1 + max((int(e.get("id", 0)) for e in entries), default=0)
    return str(n)


# ---------------------------------------------------------------------------
# Redaction — the ONLY shape the model is allowed to see
# ---------------------------------------------------------------------------


def _redact(entry: dict[str, Any]) -> dict[str, Any]:
    """Strip every secret field, add safe summaries (card last-4, has_* flags).

    NEVER returns password / full PAN / CVV / note body / TOTP secret.
    """
    kind = entry.get("kind")
    safe: dict[str, Any] = {
        "id": entry.get("id"),
        "label": entry.get("label"),
        "kind": kind,
        "owner": (entry.get("owner") or "").strip().lower(),
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
    }
    if kind == KIND_LOGIN:
        safe["url"] = entry.get("url", "")
        safe["urls"] = [str(u) for u in (entry.get("urls") or []) if u]
        safe["username"] = entry.get("username", "")
        safe["has_password"] = bool(entry.get("password"))
        safe["has_totp"] = bool(entry.get("totp_secret"))
        safe["has_note"] = bool(entry.get("note"))
    elif kind == KIND_CARD:
        pan = str(entry.get("card_number", ""))
        digits = "".join(ch for ch in pan if ch.isdigit())
        safe["brand"] = entry.get("brand", "")
        safe["last4"] = digits[-4:] if len(digits) >= 4 else ""
        safe["exp_month"] = entry.get("exp_month", "")
        safe["exp_year"] = entry.get("exp_year", "")
        safe["cardholder"] = entry.get("cardholder", "")
        safe["billing_zip"] = entry.get("billing_zip", "")
        safe["has_cvv"] = bool(entry.get("cvv"))
    elif kind == KIND_NOTE:
        safe["url"] = entry.get("url", "")
        safe["has_value"] = bool(entry.get("note"))
    elif kind == KIND_PASSKEY:
        rp = str(entry.get("rp_id") or "")
        safe["rp_id"] = rp
        safe["url"] = f"https://{rp}" if rp else ""
        safe["username"] = entry.get("username", "")
        safe["sign_count"] = int(entry.get("sign_count") or 0)
        safe["auto_use"] = bool(entry.get("auto_use"))
        safe["has_private_key"] = bool(entry.get("private_key"))
    return safe


def site_origin(raw: str) -> str:
    """``https://host[:port]`` for a URL, the only form an extra site is
    stored in: an origin, never a path or query (a pasted sign-in URL can
    carry a one-time token). Raises VaultError when there is no web host."""
    from urllib.parse import urlsplit
    v = (raw or "").strip()
    if v and "://" not in v:
        v = "https://" + v
    try:
        parts = urlsplit(v)
        host = (parts.hostname or "").strip(".").lower()
        port = parts.port
    except ValueError as e:
        raise VaultError(f"not a web address: {raw!r}") from e
    if parts.scheme not in ("http", "https") or not host or any(
            ch in host for ch in " /\\@"):
        raise VaultError(f"not a web address: {raw!r}")
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def _host_of(raw: str) -> str:
    try:
        return site_origin(raw).split("://", 1)[1]
    except VaultError:
        return ""


def add_site(entry_id: str, url: str) -> tuple[dict[str, Any], bool]:
    """Remember that this LOGIN entry is also used on ``url``'s site.

    Stores only the origin, never twice for one host (its primary ``url``
    counts), and returns ``(redacted entry, added)``. Ownership is the
    CALLER's check (the /api/vault route 404s anyone else's entry first)."""
    origin = site_origin(url)
    host = origin.split("://", 1)[1]
    entries = _load_store()
    for e in entries:
        if str(e.get("id")) != str(entry_id):
            continue
        if e.get("kind") != KIND_LOGIN:
            raise VaultError("only a login can be used on more sites")
        urls = [str(u) for u in (e.get("urls") or []) if u]
        known = {_host_of(u) for u in [str(e.get("url") or ""), *urls]}
        if host in known:
            return _redact(e), False
        e["urls"] = [*urls, origin]
        e["updated_at"] = int(time.time())
        _save_store(entries)
        return _redact(e), True
    raise VaultError(f"no vault entry with id {entry_id!r}")


def owned_by(entry: dict[str, Any], owner: str | None,
             *, owner_is_primary: bool = False) -> bool:
    """True when this (redacted or full) entry belongs to ``owner``.

    Entries written before per-user ownership have no ``owner`` field and
    belong to the PRIMARY user alone — the same legacy rule the task store
    applies to NULL-owner rows.
    """
    e_owner = (entry.get("owner") or "").strip().lower()
    if e_owner:
        return bool(owner) and e_owner == owner.strip().lower()
    return owner_is_primary


# ---------------------------------------------------------------------------
# Model-safe public API (safe to call from the brain / a tool)
# ---------------------------------------------------------------------------


def is_provisioned() -> bool:
    """True if the vault has been initialized (flag + key present)."""
    return _flag_file().exists() and _key_file().exists()


def list_entries(
    kind: str | None = None,
    owner: str | None = None,
    *,
    owner_is_primary: bool = False,
) -> list[dict[str, Any]]:
    """Redacted list of stored entries. NO secret values. Safe for the model.

    ``owner=None`` keeps the legacy unscoped view (automation + CLI callers).
    With an owner, only THEIR entries return — plus legacy unowned ones when
    ``owner_is_primary`` (see ``owned_by``).
    """
    entries = _load_store()
    if owner is not None:
        entries = [
            e for e in entries
            if owned_by(e, owner, owner_is_primary=owner_is_primary)
        ]
    out = [_redact(e) for e in entries]
    if kind:
        out = [e for e in out if e["kind"] == kind]
    return out


def import_meta(owner: str, *, owner_is_primary: bool = False) -> dict[str, dict[str, str]]:
    """``{entry id: {source, ref, fp}}`` for ``owner``'s entries: the
    bookkeeping a re-import matches on (see ``neo.core.vault_import``).

    Server-side only. ``fp`` is a digest of the secret values an import last
    wrote, so a re-import can tell "unchanged" without ever reading a
    plaintext back out of the store. Scoped like ``list_entries``: another
    owner's entries never appear."""
    out: dict[str, dict[str, str]] = {}
    for e in _load_store():
        if not owned_by(e, owner, owner_is_primary=owner_is_primary):
            continue
        out[str(e.get("id"))] = {
            "source": str(e.get("import_source") or ""),
            "ref": str(e.get("import_ref") or ""),
            "fp": str(e.get("import_fp") or ""),
        }
    return out


def get_entry_safe(entry_id: str) -> dict[str, Any] | None:
    """Redacted single entry, or None. Safe for the model."""
    for e in _load_store():
        if str(e.get("id")) == str(entry_id):
            return _redact(e)
    return None


def add_entry(
    label: str,
    kind: str,
    *,
    url: str = "",
    username: str = "",
    password: str = "",
    totp_secret: str = "",
    card_number: str = "",
    brand: str = "",
    exp_month: str = "",
    exp_year: str = "",
    cvv: str = "",
    cardholder: str = "",
    billing_zip: str = "",
    note: str = "",
    owner: str = "",
) -> dict[str, Any]:
    """Create an entry. Returns the REDACTED view (never echoes secrets back).

    Values come from a human channel (the web app /vault UI or the terminal CLI),
    never from a secret pasted into chat. ``owner`` is the email of the person
    the entry belongs to; empty means legacy/primary-owned.
    """
    if kind not in KINDS:
        raise VaultError(f"unknown kind {kind!r}; expected one of {KINDS}")
    if not label.strip():
        raise VaultError("label is required")
    entries = _load_store()
    now = int(time.time())
    entry: dict[str, Any] = {
        "id": _next_id(entries), "label": label.strip(), "kind": kind,
        "owner": owner.strip().lower(), "created_at": now, "updated_at": now,
    }
    if kind == KIND_LOGIN:
        entry.update(
            url=url.strip(), username=username.strip(),
            password=password, totp_secret=totp_secret.strip(),
        )
    elif kind == KIND_CARD:
        entry.update(
            card_number="".join(ch for ch in card_number if ch.isdigit()),
            brand=brand.strip(), exp_month=str(exp_month).strip(),
            exp_year=str(exp_year).strip(), cvv=str(cvv).strip(),
            cardholder=cardholder.strip(), billing_zip=str(billing_zip).strip(),
        )
    elif kind == KIND_NOTE:
        entry.update(url=url.strip(), note=note)
    entries.append(entry)
    _save_store(entries)
    return _redact(entry)


def update_entry(entry_id: str, **fields: Any) -> dict[str, Any]:
    """Patch fields on an existing entry. Returns the redacted view.

    Only pass fields the human actually changed; empty strings overwrite.
    """
    entries = _load_store()
    for e in entries:
        if str(e.get("id")) == str(entry_id):
            for k, v in fields.items():
                # id/kind are identity; owner moves only via a deliberate
                # terminal edit, never through a web PATCH.
                # urls grows only through add_site (origin-normalised, deduped).
                if k in ("id", "kind", "owner", "created_at", "updated_at", "urls"):
                    continue
                # A passkey's key material, RP and counter move only through
                # add_passkey / set_passkey_* (never a generic PATCH).
                if e.get("kind") == KIND_PASSKEY and k in (
                        *SERVER_ONLY_FIELDS, "rp_id", "sign_count", "auto_use"):
                    continue
                if k == "card_number":
                    v = "".join(ch for ch in str(v) if ch.isdigit())
                e[k] = v
            e["updated_at"] = int(time.time())
            _save_store(entries)
            return _redact(e)
    raise VaultError(f"no vault entry with id {entry_id!r}")


def delete_entry(entry_id: str) -> bool:
    """Remove an entry. Returns True if one was removed."""
    entries = _load_store()
    kept = [e for e in entries if str(e.get("id")) != str(entry_id)]
    if len(kept) == len(entries):
        return False
    _save_store(kept)
    return True


# ---------------------------------------------------------------------------
# Passkeys. Written ONLY from the pane's virtual authenticator
# (neo.web.pane_passkeys) after a registration the human ran in their own
# pane; read in plaintext only by that module, to hand the key back to a
# virtual authenticator over CDP. Never to a client, a model or a log.
# ---------------------------------------------------------------------------


def normalize_rp_id(rp_id: str) -> str:
    """A bare lowercase host: what a WebAuthn RP ID is. Raises on anything
    else (a scheme, a path, a port, whitespace)."""
    v = (rp_id or "").strip().strip(".").lower()
    if (not v or "." not in v and v != "localhost") or any(
            ch in v for ch in " /\\:@?#"):
        raise VaultError(f"not an RP ID: {rp_id!r}")
    return v


def add_passkey(label: str, *, rp_id: str, credential_id: str, private_key: str,
                user_handle: str = "", sign_count: int = 0, username: str = "",
                owner: str) -> dict[str, Any]:
    """Store one WebAuthn credential (CDP's base64 shape: ``credential_id``,
    ``private_key`` = PKCS#8 DER, ``user_handle``). Owner is REQUIRED: a
    passkey is never legacy/primary-owned. Returns the redacted view."""
    owner = (owner or "").strip().lower()
    if not owner:
        raise VaultError("a passkey needs an owner")
    rp = normalize_rp_id(rp_id)
    if not credential_id or not private_key:
        raise VaultError("credential_id and private_key are required")
    for v in (credential_id, private_key, user_handle):
        try:
            base64.b64decode(v or "", validate=True)
        except Exception as e:  # noqa: BLE001
            raise VaultError("passkey fields must be base64") from e
    entries = _load_store()
    now = int(time.time())
    entry: dict[str, Any] = {
        "id": _next_id(entries), "label": (label or f"Neo passkey - {rp}").strip(),
        "kind": KIND_PASSKEY, "owner": owner, "created_at": now, "updated_at": now,
        "rp_id": rp, "credential_id": credential_id, "private_key": private_key,
        "user_handle": user_handle or "", "sign_count": max(0, int(sign_count or 0)),
        "username": (username or "").strip()[:320], "auto_use": False,
    }
    entries.append(entry)
    _save_store(entries)
    return _redact(entry)


def _passkey_mut(entry_id: str, fn) -> dict[str, Any]:
    entries = _load_store()
    for e in entries:
        if str(e.get("id")) == str(entry_id):
            if e.get("kind") != KIND_PASSKEY:
                raise VaultError("not a passkey")
            if fn(e):
                e["updated_at"] = int(time.time())
                _save_store(entries)
            return _redact(e)
    raise VaultError(f"no vault entry with id {entry_id!r}")


def set_passkey_sign_count(entry_id: str, sign_count: int) -> dict[str, Any]:
    """Record the authenticator's counter after a use. Only ever moves
    FORWARD: an RP that checks counters treats a regression as a clone."""
    n = max(0, int(sign_count or 0))

    def _f(e: dict[str, Any]) -> bool:
        if n > int(e.get("sign_count") or 0):
            e["sign_count"] = n
            return True
        return False
    return _passkey_mut(entry_id, _f)


def set_passkey_auto_use(entry_id: str, on: bool) -> dict[str, Any]:
    """The owner's "let Neo use this passkey automatically" switch."""
    def _f(e: dict[str, Any]) -> bool:
        if bool(e.get("auto_use")) == bool(on):
            return False
        e["auto_use"] = bool(on)
        return True
    return _passkey_mut(entry_id, _f)


def client_view(entry: dict[str, Any]) -> dict[str, Any]:
    """A plaintext entry minus what never leaves the server (the reveal
    route's shape): a passkey's private key, handle and id stay here."""
    return {k: v for k, v in entry.items() if k not in SERVER_ONLY_FIELDS}


# ---------------------------------------------------------------------------
# AUTOMATION-ONLY reveal + fill helpers.
#
# ⚠  reveal() RETURNS PLAINTEXT SECRETS. Its result must NEVER be returned to
#    the model, printed to a reply, or logged. Only the browser-automation
#    layer calls these, and the plaintext stays inside the function scope
#    where it is typed straight into a page field.
# ---------------------------------------------------------------------------


def reveal(entry_id: str) -> dict[str, Any]:
    """AUTOMATION ONLY. Full plaintext entry (password, PAN, CVV).

    Do NOT surface the return value anywhere a model or human-facing reply
    can see it. Intended solely to feed ``page.fill(...)`` in an automation.
    """
    for e in _load_store():
        if str(e.get("id")) == str(entry_id):
            return dict(e)
    raise VaultError(f"no vault entry with id {entry_id!r}")


def fill_login(page: Any, entry_id: str, *, user_selector: str,
               pass_selector: str, submit_selector: str | None = None) -> None:
    """Type a stored login into a Playwright ``page``. Returns nothing.

    The password is read from the vault and typed directly into the field;
    it is never returned, logged, or exposed to the caller.
    """
    e = reveal(entry_id)
    if e.get("kind") != KIND_LOGIN:
        raise VaultError(f"entry {entry_id} is not a login")
    if e.get("username"):
        page.fill(user_selector, e["username"])
    page.fill(pass_selector, e.get("password", ""))
    if submit_selector:
        page.click(submit_selector)


def fill_card(page: Any, entry_id: str, selectors: dict[str, str]) -> None:
    """Type a stored card into a Playwright ``page``. Returns nothing.

    ``selectors`` maps field name -> CSS/role selector. Recognized keys:
    number, exp_month, exp_year, cvv, cardholder, zip. Only the keys present
    are filled, so it adapts to whatever the checkout form exposes.
    """
    e = reveal(entry_id)
    if e.get("kind") != KIND_CARD:
        raise VaultError(f"entry {entry_id} is not a card")
    mapping = {
        "number": e.get("card_number", ""),
        "exp_month": e.get("exp_month", ""),
        "exp_year": e.get("exp_year", ""),
        "cvv": e.get("cvv", ""),
        "cardholder": e.get("cardholder", ""),
        "zip": e.get("billing_zip", ""),
    }
    for field, sel in selectors.items():
        val = mapping.get(field)
        if val:
            page.fill(sel, str(val))


# ---------------------------------------------------------------------------
# TOTP (RFC 6238) — Neo as a stored-seed authenticator app.
#
# The vault already KEEPS a ``totp_secret`` on a login entry (the base32 seed
# an authenticator-setup screen shows behind "enter a code manually"). This is
# the standard authenticator-app math that turns that seed into the current
# 6-digit code, so a sign-in automation can fill the second factor for an
# account whose owner put the seed here on purpose — the same thing 1Password
# or Bitwarden's built-in authenticator does. It is NOT a bypass: without the
# seed the owner themselves stored, it computes nothing.
# ---------------------------------------------------------------------------


def _b32_normalize(secret: str) -> bytes:
    """Decode a base32 TOTP seed as authenticator apps print it: spaces and
    case are cosmetic, and the padding is often omitted."""
    s = "".join(secret.split()).upper()
    if not s:
        raise VaultError("empty TOTP secret")
    s += "=" * (-len(s) % 8)  # restore stripped base32 padding
    try:
        return base64.b32decode(s, casefold=True)
    except Exception as exc:  # noqa: BLE001
        raise VaultError(f"not a valid base32 TOTP secret: {exc}") from None


def totp_code(secret: str, *, digits: int = 6, period: int = 30,
              algorithm: str = "sha1", at: float | None = None) -> str:
    """Compute an RFC 6238 TOTP code from a base32 ``secret``.

    Defaults (SHA-1 / 30s / 6 digits) match every mainstream authenticator,
    including Microsoft Entra MFA's "other authenticator app" enrollment.
    ``at`` overrides the clock for testing against published vectors.
    """
    key = _b32_normalize(secret)
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, struct.pack(">Q", counter),
                      getattr(hashlib, algorithm)).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(truncated % (10 ** digits)).zfill(digits)


def totp_now(entry_id: str) -> str:
    """Current TOTP code for a login entry that has a stored seed.

    The 6-digit code is an EPHEMERAL one-time value (it rolls every 30s), not
    the seed — surfacing it to the owner to finish their own enrollment, or
    typing it into a sign-in automation, is its intended use. The seed itself
    never leaves this function via the return value.
    """
    e = reveal(entry_id)
    if e.get("kind") != KIND_LOGIN:
        raise VaultError(f"entry {entry_id} is not a login")
    seed = (e.get("totp_secret") or "").strip()
    if not seed:
        raise VaultError(f"entry {entry_id} has no TOTP secret")
    return totp_code(seed)


def fill_totp(page: Any, entry_id: str, code_selector: str,
              submit_selector: str | None = None) -> None:
    """Type the current TOTP code for ``entry_id`` into a Playwright ``page``.

    Mirrors ``fill_login``: the code is computed and typed straight into the
    field, never returned to the caller.
    """
    page.fill(code_selector, totp_now(entry_id))
    if submit_selector:
        page.click(submit_selector)


# ---------------------------------------------------------------------------
# CLI — provisioning + management from a terminal (the super admin only).
# ---------------------------------------------------------------------------


def _cli_init() -> int:
    """Generate the master key + enable flag if absent. Idempotent-safe:
    refuses to clobber an existing key (that would orphan the store)."""
    from cryptography.fernet import Fernet

    _creds_dir().mkdir(parents=True, exist_ok=True)
    key = _key_file()
    if not key.exists():
        if _store_file().exists():
            # A new key cannot open the old entries, and would hide that.
            print("The vault has saved entries but its key file is missing. "
                  f"Put {key.name} back from your backup; nothing was changed.")
            return 1
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    else:
        try:
            Fernet(key.read_bytes().strip())
        except (OSError, ValueError):
            print(f"The vault's key file ({key.name}) cannot be used. "
                  "Put it back from your backup; nothing was changed.")
            return 1
    _flag_file().touch()
    print("The vault is on. Open Settings > Vault to add your first entry.")
    return 0


def _cli_add() -> int:
    import getpass

    kind = (input(f"kind {KINDS}: ").strip() or KIND_LOGIN)
    label = input("label: ").strip()
    if kind == KIND_LOGIN:
        safe = add_entry(
            label, KIND_LOGIN,
            url=input("url: ").strip(),
            username=input("username: ").strip(),
            password=getpass.getpass("password (hidden): "),
            totp_secret=getpass.getpass("TOTP secret (blank if none): "),
        )
    elif kind == KIND_CARD:
        safe = add_entry(
            label, KIND_CARD,
            cardholder=input("cardholder name: ").strip(),
            card_number=getpass.getpass("card number (hidden): "),
            brand=input("brand (visa/mc/amex): ").strip(),
            exp_month=input("exp month (MM): ").strip(),
            exp_year=input("exp year (YYYY): ").strip(),
            cvv=getpass.getpass("cvv (hidden): "),
            billing_zip=input("billing zip: ").strip(),
        )
    else:
        safe = add_entry(label, KIND_NOTE, note=getpass.getpass("secret note (hidden): "))
    print("stored (redacted):", json.dumps(safe))
    return 0


def _cli_list() -> int:
    for e in list_entries():
        print(json.dumps(e))
    return 0


def _cli_rm(entry_id: str) -> int:
    print("removed" if delete_entry(entry_id) else "no such entry")
    return 0


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "help"
    try:
        if cmd == "init":
            return _cli_init()
        if cmd == "add":
            return _cli_add()
        if cmd == "list":
            return _cli_list()
        if cmd == "rm" and len(args) > 1:
            return _cli_rm(args[1])
    except VaultDisabled as e:
        print(f"vault disabled: {e}")
        return 2
    print("usage: python3 -m neo.core.vault {init|add|list|rm <id>}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
