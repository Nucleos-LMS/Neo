"""Record-driven OAuth connect for ANY app: ``/auth/<slug>/start`` + callback.

Previously, every OAuth connection shipped its own route module
(``neo/web/routes/slack.py`` was 405 lines of one provider's connect flow).
Which providers an org connects is deployment data, not product code, so the
flow now reads everything provider-specific off the app RECORD (org_apps,
``kind="oauth"``, field ``oauth``) and this module is the one engine behind
them all. Nothing here names a provider.

The record's ``oauth`` block (validated by :func:`validate_oauth`)::

    {
      "authorize_url": "https://provider.example/oauth/authorize",
      "token_url":     "https://provider.example/oauth/token",
      "scopes":        ["read", "write"],
      "scope_param":   "scope",       # the authorize query param ("user_scope"…)
      "scope_separator": " ",
      "send_grant_type": true,        # add grant_type=authorization_code
      "ok_field":      null,          # a response bool that must be true
      "token_fields":  {"access_token": "access_token", ...},  # out -> dotted path
      "optional_fields": ["refresh_token"],  # written only when present
      "token_defaults":  {"token_type": "bearer"},
      "expires_in_field": "expires_in",
      "required_field":   "access_token",
      "account_field":    null,       # stored key shown as "Account:" on success
      "connected_text":   "…",        # plain text for the success page
      "refresh":          true,       # opt in: refresh near expiry (below)
      "client_auth":      "body",     # or "basic": id/secret in an Authorization header
      "setup": {"console_url": "https://…", "steps": ["…"], "manifest": false,
                "field_checks": {…}, "strict_redirect": true,
                "live_check": {…}}       # see neo/domain/app_setup.py
    }

What is DERIVED, never stored (a record is attacker-controlled input and these
are an href, a filename the setup wizard writes secrets into, and a redirect):

  * start route ............ ``/auth/<slug>/start``
  * OAuth client file ...... ``<slug>_oauth_client.json`` in the creds dir
  * setup credential file .. the same file, keys client_id/client_secret/redirect_uri

The client file (written by a super admin through the setup wizard) may
override ``authorization_endpoint`` / ``token_endpoint`` and the scope list
(``scopes`` or the legacy ``<scope_param>s`` key) — it is trusted, the record
is not.

REFRESH (opt-in, ``"refresh": true``). A provider that issues short-lived
access tokens plus a refresh_token is useless an hour after connect unless
something redeems the refresh_token. :func:`fresh_blob` is the ONE entry
point every reader of a kind="oauth" token goes through (app_credentials,
the app runner's script identity, the service-unit credential): it returns
the stored blob, refreshed first when it is within ``REFRESH_SKEW_S`` of its
recorded ``expires_at``. The refresh POSTs the record's ``token_url`` (or the
trusted client file's ``token_endpoint``) with ``grant_type=refresh_token``
and the client credentials from ``<slug>_oauth_client.json``, maps the reply
through the same ``token_fields`` as the connect, KEEPS the old refresh_token
when the reply omits one, and writes atomically.

Single flight per (slug, person): an flock on ``<token_file>.lock`` -- the
same lock the dashboard's manual Refresh takes -- and the blob is RE-READ
inside it, so N concurrent readers produce one provider call and a rotated
refresh_token is never replayed. No database handle is held across the HTTP
call (the record is resolved first, so callers do not queue up).

A refusal from the provider (4xx: revoked, invalid_grant) stamps
``last_refresh_error`` on the blob -- the dashboard's existing "expired /
reconnect" state -- and fresh_blob returns None, which every consumer already
treats as "not connected" (a connect card), never a crash. A transient
failure (network, 5xx, lock wait timed out) returns the blob unchanged.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from neo.core import net_reach

log = logging.getLogger("neo.app_auth")

KIND = "oauth"
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # once the legacy turn account, now deleted

# Login providers own /auth/<provider>/callback in neo/web/routes/auth.py.
# A record by one of these names could never receive its callback.
RESERVED_SLUGS = ("google", "microsoft")

_KEYS = {
    "authorize_url", "token_url", "scopes", "scope_param", "scope_separator",
    "send_grant_type", "ok_field", "token_fields", "optional_fields",
    "token_defaults", "expires_in_field", "required_field", "account_field",
    "connected_text", "setup", "refresh", "client_auth", "revoke",
}
_SETUP_KEYS = {"console_url", "steps", "manifest",
               # S2: record-declared wizard checks (neo/domain/app_setup.py)
               "field_checks", "strict_redirect", "live_check"}
_IDENT = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_PATH = r"^[A-Za-z_][A-Za-z0-9_]{0,63}(\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,4}$"
CREDENTIAL_KEYS = ("client_id", "client_secret", "redirect_uri")


# --- derived names -----------------------------------------------------------

def start_route(slug: str) -> str:
    return f"/auth/{slug}/start"


def callback_path(slug: str) -> str:
    return f"/auth/{slug}/callback"


def client_file_name(slug: str) -> str:
    return f"{slug}_oauth_client.json"


def setup_recipe(slug: str, block: dict | None) -> dict | None:
    """The setup-wizard recipe for an oauth record: steps/console from the
    record, the credential file DERIVED from the slug."""
    setup = (block or {}).get("setup")
    if not isinstance(setup, dict):
        return None
    from neo.domain import app_setup  # noqa: WPS433
    return {
        "console_url": setup.get("console_url"),
        # a manifest is offered only where a shipped template exists for
        # the slug (neo/domain/app_records/manifests/<slug>.json)
        "manifest": bool(setup.get("manifest")) and app_setup.has_manifest(slug),
        "credential_file": client_file_name(slug),
        "credential_keys": CREDENTIAL_KEYS,
        "steps": tuple(setup.get("steps") or ()),
    }


# --- validation --------------------------------------------------------------

def validate_oauth(block: Any, slug: str = "") -> list[str]:
    """All the reasons this ``oauth`` block can't be stored ([] = fine)."""
    import re

    from neo.domain.org_apps import _url_problem  # noqa: WPS433 — one URL rule

    errs: list[str] = []
    if slug in RESERVED_SLUGS:
        errs.append(f"slug '{slug}' is a sign-in provider; an oauth app "
                    "cannot use it")
    if not isinstance(block, dict):
        return errs + ["oauth must be an object"]
    bad = set(block) - _KEYS
    if bad:
        errs.append(f"oauth: unknown keys {sorted(bad)}")
    for f in ("authorize_url", "token_url"):
        if not block.get(f):
            errs.append(f"oauth.{f} is required")
        else:
            p = _url_problem(block[f], f"oauth.{f}")
            if p:
                errs.append(p)
    scopes = block.get("scopes")
    if scopes is not None and (
            not isinstance(scopes, list) or len(scopes) > 64
            or not all(isinstance(s, str) and s and len(s) <= 200
                       and not any(c in s for c in " ,\r\n\t&#?")
                       for s in scopes)):
        errs.append("oauth.scopes must be a list of at most 64 scope names")
    sp = block.get("scope_param")
    if sp is not None and not (isinstance(sp, str) and re.match(_IDENT, sp)):
        errs.append("oauth.scope_param must be a plain parameter name")
    sep = block.get("scope_separator")
    if sep is not None and sep not in (" ", ",", "+"):
        errs.append("oauth.scope_separator must be ' ', ',' or '+'")
    if block.get("send_grant_type") is not None and \
            not isinstance(block["send_grant_type"], bool):
        errs.append("oauth.send_grant_type must be true or false")
    for f in ("ok_field", "expires_in_field"):
        v = block.get(f)
        if v is not None and not (isinstance(v, str) and re.match(_PATH, v)):
            errs.append(f"oauth.{f} must be a dotted field path")
    tf = block.get("token_fields")
    if tf is not None:
        if not isinstance(tf, dict) or not tf or len(tf) > 32:
            errs.append("oauth.token_fields must map 1-32 stored keys to "
                        "response paths")
        else:
            for k, v in tf.items():
                if not re.match(_IDENT, str(k)) or not (
                        isinstance(v, str) and re.match(_PATH, v)):
                    errs.append(f"oauth.token_fields: bad entry {k!r}")
    keys = set(tf) if isinstance(tf, dict) else {"access_token"}
    of = block.get("optional_fields")
    if of is not None and (not isinstance(of, list)
                           or not all(isinstance(x, str) for x in of)):
        errs.append("oauth.optional_fields must be a list of stored keys")
    td = block.get("token_defaults")
    if td is not None and (
            not isinstance(td, dict) or len(td) > 32
            or not all(re.match(_IDENT, str(k)) and isinstance(v, (str, int, bool))
                       for k, v in td.items())):
        errs.append("oauth.token_defaults must map stored keys to scalars")
    for f in ("required_field", "account_field"):
        v = block.get(f)
        if v is not None and v not in keys:
            errs.append(f"oauth.{f} must name a key of token_fields")
    if block.get("refresh") is not None and \
            not isinstance(block["refresh"], bool):
        errs.append("oauth.refresh must be true or false")
    elif block.get("refresh") and isinstance(tf, dict) \
            and "refresh_token" not in tf:
        errs.append("oauth.refresh needs a refresh_token entry in "
                    "oauth.token_fields")
    if block.get("client_auth") not in (None, "body", "basic"):
        errs.append("oauth.client_auth must be 'body' or 'basic'")
    ct = block.get("connected_text")
    if ct is not None and (not isinstance(ct, str) or len(ct) > 500):
        errs.append("oauth.connected_text must be text of at most 500 chars")
    if block.get("revoke") is not None:
        from neo.core import vendor_revoke  # noqa: WPS433
        errs += vendor_revoke.problems(block["revoke"], block.get("token_url"))
    setup = block.get("setup")
    if setup is not None:
        if not isinstance(setup, dict):
            errs.append("oauth.setup must be an object")
        else:
            sbad = set(setup) - _SETUP_KEYS
            if sbad:
                errs.append(f"oauth.setup: unknown keys {sorted(sbad)}")
            if setup.get("console_url") is not None:
                p = _url_problem(setup["console_url"], "oauth.setup.console_url")
                if p:
                    errs.append(p)
            steps = setup.get("steps")
            if steps is not None and (
                    not isinstance(steps, list) or len(steps) > 20
                    or not all(isinstance(s, str) and len(s) <= 1000
                               for s in steps)):
                errs.append("oauth.setup.steps must be a list of at most 20 "
                            "strings")
            if setup.get("manifest") is not None and \
                    not isinstance(setup["manifest"], bool):
                errs.append("oauth.setup.manifest must be true or false")
            from neo.domain import app_setup  # noqa: WPS433
            errs += app_setup.validate_setup_extras(setup, block)
    return errs


# --- record + client resolution ---------------------------------------------

def oauth_record(slug: str, viewer: str | None = None) -> dict | None:
    """The enabled ``kind="oauth"`` record for ``slug`` that ``viewer`` may
    see, or None. ``viewer=None`` is unscoped (internal callers only)."""
    from neo.domain import app_seed, org_apps  # noqa: WPS433

    try:
        app_seed.ensure_once()  # a shipped record (slack) exists before lookup
        spec = org_apps.get_spec(slug)
    except Exception:  # noqa: BLE001
        log.warning("app_auth: record lookup failed slug=%s", slug, exc_info=True)
        return None
    if not spec or spec.get("kind") != KIND or not isinstance(spec.get("oauth"), dict):
        return None
    if not spec.get("_enabled", True) or org_apps.is_archived(slug):
        return None
    if viewer is not None and not org_apps.can_view(slug, viewer):
        return None
    return spec


class ClientMissing(RuntimeError):
    pass


def client_path(slug: str) -> Path:
    from neo.core import paths as _paths  # noqa: WPS433
    return _paths.creds_dir() / client_file_name(slug)


def _provider_client(slug: str) -> dict[str, str]:
    """The org's OAuth app for ``slug`` from ORG SETTINGS + VAULT, when a
    connection provider (neo/core/conn_providers) owns this slug and the org
    admin set it there. {} otherwise. Env is deliberately not read here: this
    engine never read env, so an env var cannot start a connect that was off.
    """
    try:
        from neo.core import conn_providers as cp  # noqa: WPS433
        p = cp.for_slug(slug)
        if p is None or p.resolve is None:
            return {}
        cid = cp.setting(f"oauth_{p.id}_client_id")
        if not cid:
            return {}
        out = {"client_id": cid}
        secret = cp.system_secret(p.secret_name) if p.secret_name else ""
        if secret:
            out["client_secret"] = secret
        return out
    except Exception:  # noqa: BLE001 -- unreadable settings: the file, as before
        return {}


def load_client(slug: str) -> dict[str, Any]:
    """The OAuth client for ``slug``: the creds-dir file, with the org's
    settings/vault app (``_provider_client``) laid over it. Settings win for
    client_id/secret; the file still supplies redirect_uri and scope
    overrides. Either source alone is enough."""
    from neo.domain import org_apps  # noqa: WPS433
    why = org_apps.borrowed_key_refusal(slug)
    if why:
        raise ClientMissing(why)
    path = client_path(slug)
    over = _provider_client(slug)
    try:
        cfg = json.loads(path.read_text())
    except FileNotFoundError:
        if over:
            return dict(over)
        raise ClientMissing(f"OAuth client for {slug} is not configured") from None
    except Exception as e:  # noqa: BLE001
        if over:
            return dict(over)
        raise ClientMissing(f"OAuth client for {slug} is unreadable: {e}") from None
    if isinstance(cfg, dict) and over:
        if over["client_id"] != cfg.get("client_id"):
            # A different app: the file's secret belongs to the OLD client.
            cfg = {k: v for k, v in cfg.items() if k != "client_secret"}
        cfg = {**cfg, **over}
    if not isinstance(cfg, dict) or not cfg.get("client_id"):
        raise ClientMissing(f"OAuth client for {slug} has no client_id")
    return cfg


def has_client(slug: str) -> bool:
    try:
        return bool(load_client(slug))
    except ClientMissing:
        return client_path(slug).exists()


def _scope_param(block: dict) -> str:
    return block.get("scope_param") or "scope"


def scopes_for(block: dict, client: dict) -> str:
    """Joined scope string: the client file's override (``scopes`` or the
    legacy ``<scope_param>s`` key) wins over the record's list."""
    sep = block.get("scope_separator") or " "
    for key in ("scopes", f"{_scope_param(block)}s"):
        v = client.get(key)
        if isinstance(v, (list, tuple)) and v:
            return sep.join(v)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return sep.join(block.get("scopes") or ())


def redirect_uri(slug: str, client: dict, origin: str) -> str:
    return client.get("redirect_uri") or f"{origin.rstrip('/')}{callback_path(slug)}"


def authorize_url(slug: str, block: dict, client: dict, state: str,
                  origin: str) -> str:
    params = {
        "client_id": client["client_id"],
        _scope_param(block): scopes_for(block, client),
        "redirect_uri": redirect_uri(slug, client, origin),
        "state": state,
    }
    if block.get("send_grant_type", True):
        params["response_type"] = "code"
    base = client.get("authorization_endpoint") or block["authorize_url"]
    return f"{base}?{urllib.parse.urlencode(params)}"


def _client_auth(block: dict, form: dict[str, str]) -> dict[str, str]:
    """Where the client credentials travel. ``client_auth: "basic"`` takes them
    out of ``form`` and returns the Authorization header that carries them;
    otherwise they stay in the form and there is no header."""
    if block.get("client_auth") != "basic":
        return {}
    pair = f"{form.pop('client_id', '')}:{form.pop('client_secret', '')}"
    return {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()}


def _token_url(slug: str, block: dict, client: dict) -> str:
    """Where the key and the client's secret are sent. The client file may name another
    address; for an app that ships with Neo it has to be one of the provider's own (a
    look-up may have filled that file in). Raises ValueError otherwise."""
    from neo.core import app_plugins, service_api  # noqa: WPS433
    own, url = block["token_url"], client.get("token_endpoint")
    if not url or slug not in app_plugins.shipped_slugs():
        return url or own
    domain = ".".join((urllib.parse.urlsplit(own).hostname or "").split(".")[-2:])
    return service_api.own_address(url, own, domain, ValueError)


def exchange_code(slug: str, block: dict, client: dict, code: str,
                  origin: str) -> dict[str, Any]:
    """POST the code to the token endpoint (form-urlencoded)."""
    form = {
        "client_id": client["client_id"],
        "client_secret": client.get("client_secret", ""),
        "code": code,
        "redirect_uri": redirect_uri(slug, client, origin),
    }
    if block.get("send_grant_type", True):
        form["grant_type"] = "authorization_code"
    auth = _client_auth(block, form)
    req = urllib.request.Request(
        _token_url(slug, block, client),
        data=urllib.parse.urlencode(form).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json", **auth},
        method="POST",
    )
    with net_reach.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode()
    try:
        return json.loads(raw)
    except ValueError:
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}


# --- response -> stored token -----------------------------------------------

def _dig(obj: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def response_problem(block: dict, resp: dict) -> str | None:
    """Why this token response is a failure, or None."""
    okf = block.get("ok_field")
    if okf and not _dig(resp, okf):
        return f"provider refused: {resp.get('error') or 'not ok'}"
    if resp.get("error") and not okf:
        return f"provider refused: {resp.get('error')}"
    req = block.get("required_field") or "access_token"
    tf = block.get("token_fields") or {"access_token": "access_token"}
    if not _dig(resp, tf.get(req, req)):
        return f"no {req} in the provider's response (check the scopes requested)"
    return None


def token_blob(block: dict, resp: dict, email: str | None,
               now: int | None = None) -> dict[str, Any]:
    now = int(now if now is not None else time.time())
    tf = block.get("token_fields") or {
        "access_token": "access_token", "refresh_token": "refresh_token",
        "token_type": "token_type", "scope": "scope"}
    optional = set(block.get("optional_fields") or ("refresh_token",))
    defaults = block.get("token_defaults") or {}
    out: dict[str, Any] = {}
    for key, path in tf.items():
        val = _dig(resp, path)
        if val is None and key in defaults:
            val = defaults[key]
        if val is None and key in optional:
            continue
        if key in optional and val in ("",):
            continue
        out[key] = val
    out["issued_at"] = now
    out["vault_owner"] = (email or "").strip().lower() or None
    exp = block.get("expires_in_field", "expires_in")
    if exp:
        try:
            secs = _dig(resp, exp)
            if secs:
                out["expires_at"] = now + int(secs)
        except (TypeError, ValueError):
            pass
    return out


def _connections():
    from neo.core import connections  # noqa: WPS433
    return connections


def persist(slug: str, blob: dict[str, Any], email: str) -> Path:
    """Atomic write into the signed-in person's own vault + enable flag +
    the read ACL the agent user needs. Paths come from connections (the
    record's token_file/flag_file and identity rules), never from here."""
    conns = _connections()
    email = conns.require_person(email)   # blank must never land on the primary's file
    out = conns.token_path(email, slug)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=f".{out.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(blob, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.chmod(out, 0o640)
    except OSError:
        log.warning("app_auth: chmod failed on %s", out, exc_info=True)
    targets = [str(out)]
    flag = conns.flag_path(email, slug)
    if flag is not None:
        try:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
            os.chmod(flag, 0o640)
            targets.append(str(flag))
        except OSError:
            log.warning("app_auth: flag touch failed on %s", flag, exc_info=True)
    if shutil.which("setfacl"):
        try:
            subprocess.run(["setfacl", "-m", f"u:{ACL_READ_USER}:r", *targets],
                           check=False, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            log.warning("app_auth: setfacl failed", exc_info=True)
    log.info("app_auth: saved %s token for %s", slug, email)
    return out


def consented(spec: dict | None) -> str:
    """What a person agrees to when they connect: who the connection is for and
    where it is sent."""
    from neo.domain import org_apps  # noqa: WPS433
    s = spec or {}
    return json.dumps([s.get("identity_mode"), bool(s.get("per_user_only")),
                       org_apps.credential_destinations(s)], sort_keys=True)


def persist_for(stamp: tuple[str, int] | None, slug: str, blob: dict[str, Any],
                email: str, agreed: str | None = None) -> Path:
    """``persist``, unless the app at ``stamp`` (org_apps.record_stamp) was
    deleted meanwhile: its next owner would find the sign-in. Nor when the
    record no longer says what was ``agreed`` (consented). ValueError then."""
    from neo.domain import org_apps  # noqa: WPS433
    conns = _connections()
    # The first look-up in a process may write to the database held below.
    conns.token_path(conns.require_person(email), slug)
    with org_apps.still_registered(slug, stamp):
        if agreed is not None and consented(org_apps.get_spec(slug)) != agreed:
            raise ValueError("the app's settings changed while you were signing in")
        return persist(slug, blob, email)


# --- refresh (opt-in per record: oauth.refresh = true) -----------------------

REFRESH_SKEW_S = 120          # refresh this long before the recorded expiry
REFRESH_HTTP_TIMEOUT_S = 15
LOCK_WAIT_S = 20.0            # longest a reader waits on another's refresh
ERROR_KEY = "last_refresh_error"   # the dashboard's "expired" marker

_proc_locks: dict[str, threading.Lock] = {}
_proc_locks_guard = threading.Lock()


def refresh_enabled(block: dict | None) -> bool:
    """Has this record opted in to automatic refresh? Exactly ``True``."""
    return isinstance(block, dict) and block.get("refresh") is True


def needs_refresh(blob: dict | None, now: float | None = None) -> bool:
    """Is ``blob`` within REFRESH_SKEW_S of (or past) its recorded expiry and
    holding a refresh_token to redeem? No expires_at = never."""
    if not isinstance(blob, dict) or not blob.get("refresh_token"):
        return False
    if blob.get(ERROR_KEY):
        return False   # a refused grant stays refused until a reconnect
    try:
        exp = int(blob.get("expires_at") or 0)
    except (TypeError, ValueError):
        return False
    if exp <= 0:
        return False
    now = time.time() if now is None else now
    return now >= exp - REFRESH_SKEW_S


def _post_form(url: str, form: dict[str, str],
               headers: dict[str, str] | None = None) -> tuple[int, str]:
    """POST form-urlencoded -> (status, body). The test seam."""
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json", **(headers or {})},
        method="POST")
    try:
        with net_reach.urlopen(req, timeout=REFRESH_HTTP_TIMEOUT_S) as r:
            return r.getcode(), r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def _write_blob(path: Path, blob: dict[str, Any]) -> None:
    """Atomic replace keeping the mode and the turn account's read ACL (a
    rename makes a new inode, which would otherwise drop the ACL)."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(blob, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if shutil.which("setfacl"):
        try:
            subprocess.run(["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(path)],
                           check=False, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            log.warning("app_auth: setfacl failed", exc_info=True)


def _write_refreshed(stamp: tuple[str, int] | None, slug: str, path: Path,
                     blob: dict[str, Any]) -> None:
    """``_write_blob`` for the app at ``stamp``; ValueError when it is gone,
    OSError when that cannot be told: what keeps the database busy can be the
    delete of this very app."""
    from neo.domain import org_apps  # noqa: WPS433
    try:
        # The provider may have ended the old token: not given up soon.
        with org_apps.still_registered(slug, stamp, tries=3):
            _write_blob(path, blob)
    except sqlite3.Error as e:
        raise OSError("the database is busy") from e


def _read_blob(path: Path) -> dict | None:
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


class _SingleFlight:
    """In-process lock + cross-process flock on ``<token_file>.lock`` (the
    convention integrations_registry.refresh_oauth_token already uses), both
    with a bounded wait. ``acquired`` is False on timeout."""

    def __init__(self, path: Path, wait_s: float):
        self.path, self.wait_s = Path(path), wait_s
        self.acquired = False
        self._tl: threading.Lock | None = None
        self._fh = None

    def __enter__(self):
        import fcntl  # noqa: WPS433
        key = str(self.path)
        with _proc_locks_guard:
            self._tl = _proc_locks.setdefault(key, threading.Lock())
        deadline = time.monotonic() + self.wait_s
        if not self._tl.acquire(timeout=max(0.0, self.wait_s)):
            self._tl = None
            return self
        try:
            self._fh = open(self.path.with_name(self.path.name + ".lock"), "a")
        except OSError:
            self._fh = None      # unwritable dir: the process lock still holds
            self.acquired = True
            return self
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.acquired = True
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        import fcntl  # noqa: WPS433
        if self._fh is not None:
            try:
                if self.acquired:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._fh.close()
        if self._tl is not None:
            self._tl.release()
        return False


#: Longer than one renewal's own HTTP limit (20 s), so a waiter sees its result.
RENEW_WAIT_S = 25.0


def renew_stored(path: Path, held: str, ask) -> dict[str, Any] | None:
    """Renew the sign-in stored at ``path``, for a wrapper with its own token
    endpoint. ``held`` is the access token the caller found refused or about to
    end; ``ask(refresh_token)`` asks the provider and returns its answer or None.

    Returns what is stored now, or None: not renewed, or not saved. A provider
    may give a new refresh token each time and end the old one, so the new one
    is saved, one renewal runs at a time, and whoever waited gets its result."""
    path = Path(path)
    with _SingleFlight(path, RENEW_WAIT_S) as lock:
        if not lock.acquired:
            log.warning("app_auth: another renewal of %s did not finish", path.name)
            return None
        blob = _read_blob(path)
        if blob is None:
            return None
        if blob.get("access_token") and blob["access_token"] != held:
            return blob                     # renewed, or connected again, meanwhile
        if not blob.get("refresh_token"):
            return None
        fresh = ask(blob["refresh_token"])
        if not isinstance(fresh, dict) or not fresh.get("access_token"):
            return None
        now = int(time.time())
        new = {**blob, "issued_at": now}
        new.pop("last_refresh_error", None)
        for k in ("access_token", "refresh_token", "token_type", "scope", "instance_url"):
            if fresh.get(k):                # none came back: the old one stays
                new[k] = fresh[k]
        new.pop("expires_at", None)         # that was the old token's
        try:
            new["expires_at"] = now + int(fresh["expires_in"])
        except (KeyError, TypeError, ValueError):
            pass
        stored = _read_blob(path)
        if stored is None:
            return None                     # disconnected meanwhile: stays so
        if stored.get("access_token") != blob.get("access_token"):
            return stored                   # connected again meanwhile: that one counts
        try:
            _write_blob(path, new)
        except OSError:
            log.exception("app_auth: %s was renewed but not saved", path.name)
            return None
        return new


def renewed_moments_ago(path: Path | None) -> bool:
    """For a caller that opens the file afresh, and so cannot say which token
    was refused: someone else just renewed it."""
    blob = _read_blob(path) if path else None
    try:
        return 0 <= time.time() - int((blob or {})["issued_at"]) < 15
    except (KeyError, TypeError, ValueError):
        return False


def _refresh_locked(slug: str, block: dict, path: Path, *,
                    force: bool = False) -> tuple[dict | None, str]:
    """Inside the single-flight lock: re-read, refresh if still due, write.
    Returns (blob or None, state). ``force`` (a human pressed Refresh)
    retries even a refused grant and a token that is not yet due."""
    from neo.domain import org_apps  # noqa: WPS433
    stamp = org_apps.record_stamp(slug)     # before the token that is its own
    blob = _read_blob(path)
    if blob is None:
        return None, "unreadable"
    if not force:
        if blob.get(ERROR_KEY):
            return None, "reconnect_needed"
        if not needs_refresh(blob):
            return blob, "fresh"       # someone else already refreshed it
    if not blob.get("refresh_token"):
        return (None if force else blob), "no_refresh_token"
    if "record" in org_apps.unapproved(slug):
        # A task changed the record: the token may not go to an address nobody read.
        log.warning("app_auth: refresh %s waits for a person's yes to the change", slug)
        return (None if force else blob), "transient_error"
    try:
        client = load_client(slug)
    except ClientMissing as e:
        log.warning("app_auth: refresh %s skipped: %s", slug, e)
        return blob, "transient_error"
    form = {"grant_type": "refresh_token",
            "refresh_token": str(blob["refresh_token"]),
            "client_id": client["client_id"]}
    if client.get("client_secret"):
        form["client_secret"] = client["client_secret"]
    try:
        url = _token_url(slug, block, client)
    except ValueError as e:
        log.warning("app_auth: refresh %s skipped: %s", slug, e)
        return (None if force else blob), "transient_error"
    auth = _client_auth(block, form)
    try:
        status, raw = (_post_form(url, form, auth) if auth
                       else _post_form(url, form))
    except Exception as e:  # noqa: BLE001 — network: try again next read
        log.warning("app_auth: refresh %s unreachable: %s", slug,
                    type(e).__name__)
        return blob, "transient_error"
    try:
        resp = json.loads(raw) if raw.strip() else {}
    except ValueError:
        resp = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
    if not isinstance(resp, dict):
        resp = {}
    if status >= 500 or status == 429:
        log.warning("app_auth: refresh %s transient HTTP %s", slug, status)
        return blob, "transient_error"
    problem = None if 200 <= status < 300 else (
        f"HTTP {status}: {str(resp.get('error') or '')[:80]}".strip(": "))
    problem = problem or response_problem(block, resp)
    if problem:
        # The provider REFUSED (revoked / invalid_grant): durable, shown on
        # the dashboard as "expired", answered with a connect card.
        bad = dict(blob)
        bad[ERROR_KEY] = f"refresh refused: {problem}"[:200]
        try:
            _write_refreshed(stamp, slug, path, bad)
        except ValueError:
            return None, "unreadable"       # and another app's file is not touched
        except OSError:
            log.warning("app_auth: could not stamp refresh error for %s", slug)
        log.warning("app_auth: refresh %s refused (%s) -- reconnect needed",
                    slug, problem)
        return None, "reconnect_needed"
    new = token_blob(block, resp, blob.get("vault_owner"))
    # Only what the provider actually SENT replaces the stored value: a
    # refresh reply is usually a subset of the connect reply (no scope, no
    # account), and a default or a None must not wipe the original.
    tf = block.get("token_fields") or {}
    defaults = block.get("token_defaults") or {}
    merged = dict(blob)
    for k, v in new.items():
        if v is None:
            continue
        if k in defaults and k in tf and _dig(resp, tf[k]) is None \
                and k in blob:
            continue
        merged[k] = v
    if not new.get("refresh_token"):
        merged["refresh_token"] = blob["refresh_token"]   # not rotated: keep
    if "expires_at" not in new:
        merged.pop("expires_at", None)   # unknown lifetime: never loop
    merged["vault_owner"] = blob.get("vault_owner")
    merged.pop(ERROR_KEY, None)
    merged["refreshed_at"] = new["issued_at"]
    try:
        _write_refreshed(stamp, slug, path, merged)
    except ValueError as e:
        log.info("app_auth: refreshed token dropped: %s", e)
        return None, "unreadable"
    except OSError:
        # This process cannot write the vault. Use the new token now; the
        # file keeps the old grant (a rotating provider may then refuse it
        # later, which surfaces as reconnect_needed -- never silently).
        log.warning("app_auth: refreshed %s but could not save it", slug)
        return merged, "refreshed_unsaved"
    log.info("app_auth: refreshed %s token", slug)
    return merged, "refreshed"


def ensure_fresh(slug: str, path: Path | str | None, *,
                 data: dict | None = None, spec: dict | None = None,
                 now: float | None = None) -> tuple[dict | None, str]:
    """(blob, state) for the kind="oauth" token at ``path``.

    state: "not_applicable" (not an opted-in oauth record, or no expiry to
    act on -- ``data`` is returned untouched), "fresh", "refreshed",
    "refreshed_unsaved", "transient_error" (old blob returned),
    "reconnect_needed" / "unreadable" (blob None). Never raises."""
    try:
        if path is None:
            return data, "not_applicable"
        path = Path(path)
        if data is None:
            data = _read_blob(path)
        if spec is None:
            spec = oauth_record(slug)
        block = (spec or {}).get("oauth") if isinstance(spec, dict) else None
        if not (isinstance(spec, dict) and spec.get("kind") == KIND
                and refresh_enabled(block)):
            return data, "not_applicable"
        if not isinstance(data, dict):
            return data, "not_applicable"
        if data.get(ERROR_KEY):
            return None, "reconnect_needed"
        if not needs_refresh(data, now):
            return data, "fresh"
        with _SingleFlight(path, LOCK_WAIT_S) as sf:
            if not sf.acquired:
                log.warning("app_auth: refresh %s lock wait timed out", slug)
                return data, "transient_error"
            return _refresh_locked(slug, block, path)
    except Exception:  # noqa: BLE001 — a reader must never crash on refresh
        log.warning("app_auth: refresh %s failed unexpectedly", slug,
                    exc_info=True)
        return data, "transient_error"


def force_refresh(slug: str, path: Path | str) -> tuple[dict | None, str]:
    """The dashboard's Refresh button for an opted-in record: refresh now,
    under the same single-flight lock. Raises nothing; see ensure_fresh."""
    spec = oauth_record(slug)
    block = (spec or {}).get("oauth")
    if not refresh_enabled(block):
        return None, "not_applicable"
    try:
        with _SingleFlight(Path(path), LOCK_WAIT_S) as sf:
            if not sf.acquired:
                return None, "transient_error"
            return _refresh_locked(slug, block, Path(path), force=True)
    except Exception:  # noqa: BLE001
        log.warning("app_auth: forced refresh %s failed", slug, exc_info=True)
        return None, "transient_error"


def fresh_blob(slug: str, path: Path | str | None, *,
               data: dict | None = None,
               spec: dict | None = None) -> dict | None:
    """THE entry point for reading a kind="oauth" credential: the blob at
    ``path`` (``data`` if the caller already read it), refreshed when due.
    None = needs a reconnect (treat as not connected)."""
    blob, _state = ensure_fresh(slug, path, data=data, spec=spec)
    return blob
