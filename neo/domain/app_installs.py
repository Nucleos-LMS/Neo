"""External installs of a Neo app — another organisation's admin installs it.

A Neo app normally serves the people of THIS org. Some apps are worth
offering to an outside organisation too: an admin of a different Google
Workspace consents (read-only), picks what the app should look at, and the
app then treats that organisation as one more tenant. This module is that
platform piece, generic for any app; what the app DOES with a tenant
(scanning, reporting) lives in the app.

What a record declares, under ``install``::

    {"enabled": true, "provider": "google_workspace",
     "title": "Settings Reviewer",
     "description": "Read-only review of org unit settings.",
     "scopes": ["https://www.googleapis.com/auth/admin.directory.orgunit.readonly", ...],
     "config_fields": [
        {"key": "orgunits", "type": "orgunits", "label": "OUs to monitor", "required": true},
        {"key": "recipients", "type": "emails", "label": "Daily report to"}],
     "data_use": "plain-language paragraph for the privacy page",
     "support_email": "support@example.com",
     "operator": "Example Co LLC"}   # legal name shown on privacy/terms pages

Invariants, each pinned by a test:

* READ-ONLY SCOPES ONLY. ``validate_install`` refuses any scope that is not
  ``….readonly`` (or the openid/email/profile identity scopes). An app that
  wants to write in someone else's tenant is a different product with a
  different consent and does not ride this path.
* A record cannot point at a credential. The OAuth client is a flat file
  named from the slug (``app_install_client__<slug>.json``) that only an
  operator with access to the credentials directory can place. Until it
  exists the install pages answer 404 — the file IS the go-live switch.
* Tenant tokens live in the credentials directory, one flat file per
  install, never in app data. The app's shared data carries a SANITISED
  mirror (domain, status, chosen config) so its UI can show tenants.
* Uninstall revokes at Google, deletes the token file, and purges the
  tenant's config — Google's Limited Use rules require the delete.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.app_installs")

# --- providers ---------------------------------------------------------------

GOOGLE = {
    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "revoke_uri": "https://oauth2.googleapis.com/revoke",
    "userinfo_uri": "https://openidconnect.googleapis.com/v1/userinfo",
    # Admin proof: only a Workspace admin with org-unit read can list OUs.
    "ou_list_uri": "https://admin.googleapis.com/admin/directory/v1/customer/"
                   "my_customer/orgunits?type=all",
    "identity_scopes": ["openid", "https://www.googleapis.com/auth/userinfo.email"],
    "required_scopes": ["https://www.googleapis.com/auth/admin.directory.orgunit.readonly"],
}
PROVIDERS = {"google_workspace": GOOGLE}

_SCOPE_RO = re.compile(r"^https://www\.googleapis\.com/auth/[a-z0-9_.]+\.readonly$")
_IDENTITY_SCOPES = {"openid", "email", "profile",
                    "https://www.googleapis.com/auth/userinfo.email",
                    "https://www.googleapis.com/auth/userinfo.profile"}
CONFIG_TYPES = ("orgunits", "emails", "text")
_CONFIG_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_FLAT_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.json$")
MAX_EMAILS = 20
MAX_TEXT = 500
MAX_ORGUNITS = 500
STATUSES = ("active", "access_lost", "uninstalled")
MIRROR_KEY = "installs"


def is_readonly_scope(scope: str) -> bool:
    s = str(scope or "").strip()
    return s in _IDENTITY_SCOPES or bool(_SCOPE_RO.match(s))


def validate_install(block: Any, kind: str | None = None) -> list[str]:
    """Errors for an ``install`` block (empty list = fine)."""
    if block is None:
        return []
    if not isinstance(block, dict):
        return ["install must be an object"]
    errs: list[str] = []
    allowed = {"enabled", "provider", "title", "description", "scopes",
               "config_fields", "data_use", "support_email", "operator"}
    bad = set(block) - allowed
    if bad:
        errs.append(f"install: unknown keys {sorted(bad)}")
    if kind is not None and kind != "app":
        errs.append("install applies to a kind=app record")
    prov = block.get("provider")
    if prov not in PROVIDERS:
        errs.append(f"install.provider must be one of {sorted(PROVIDERS)}")
    scopes = block.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        errs.append("install.scopes must be a non-empty list")
    else:
        for s in scopes:
            if not is_readonly_scope(s):
                errs.append(f"install.scopes: '{s}' is not read-only — external "
                            "installs are read-only by design")
        if prov in PROVIDERS:
            for req in PROVIDERS[prov]["required_scopes"]:
                if req not in scopes:
                    errs.append(f"install.scopes must include {req} "
                                "(it is how an installer proves they are an admin)")
    fields = block.get("config_fields") or []
    if not isinstance(fields, list):
        errs.append("install.config_fields must be a list")
        fields = []
    seen = set()
    for f in fields:
        if not isinstance(f, dict):
            errs.append("install.config_fields entries must be objects")
            continue
        k = f.get("key")
        if not isinstance(k, str) or not _CONFIG_KEY.match(k):
            errs.append(f"install.config_fields: bad key {k!r}")
        elif k in seen:
            errs.append(f"install.config_fields: '{k}' repeats")
        seen.add(k)
        if f.get("type") not in CONFIG_TYPES:
            errs.append(f"install.config_fields.{k}: type must be one of {CONFIG_TYPES}")
        if set(f) - {"key", "type", "label", "required", "help"}:
            errs.append(f"install.config_fields.{k}: unknown keys")
    for t in ("title", "description", "data_use", "operator"):
        v = block.get(t)
        if v is not None and (not isinstance(v, str) or len(v) > 2000):
            errs.append(f"install.{t} must be a string of at most 2000 characters")
    se = block.get("support_email")
    if se is not None and (not isinstance(se, str) or not _EMAIL.match(se)):
        errs.append("install.support_email must be an email address")
    return errs


# --- the record + the operator-placed client --------------------------------


def _org_apps():
    from neo.domain import org_apps
    return org_apps


def install_spec(slug: str, *, require_client: bool = True) -> dict | None:
    """The record's install block when installs are LIVE for it, else None.
    ``require_client=False`` is for the privacy/terms pages, which Google's
    verification wants reachable before the client goes live."""
    oa = _org_apps()
    spec = oa.get_spec(slug)
    if not spec or spec.get("kind") != "app" or oa.is_archived(slug):
        return None
    block = spec.get("install")
    if not isinstance(block, dict) or not block.get("enabled"):
        return None
    if validate_install(block, spec.get("kind")):
        return None
    if require_client and load_client(slug) is None:
        return None
    out = dict(block)
    out["display_name"] = spec.get("display_name") or slug
    return out


def creds_dir() -> Path:
    from neo.core.paths import creds_dir as _cd
    return Path(_cd())


def client_path(slug: str) -> Path:
    return creds_dir() / f"app_install_client__{slug}.json"


def load_client(slug: str) -> dict | None:
    """{client_id, client_secret} from the operator-placed client file."""
    try:
        raw = json.loads(client_path(slug).read_text())
    except (OSError, ValueError):
        return None
    body = raw.get("web") or raw.get("installed") or raw
    cid, sec = body.get("client_id"), body.get("client_secret")
    if not cid or not sec:
        return None
    return {"client_id": cid, "client_secret": sec}


def _cred_path(slug: str, iid: str) -> Path:
    if not re.match(r"^[a-f0-9]{16}$", iid or ""):
        raise ValueError("bad install id")
    return creds_dir() / f"app_install__{slug}__{iid}.json"


def _write_secret(path: Path, data: dict) -> None:
    # 0o640, not 0600: 0600 zeroes the ACL mask and the service account that
    # reads credentials through the directory's default ACL loses access.
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


# --- install rows -------------------------------------------------------------


def _conn() -> sqlite3.Connection:
    conn = _org_apps()._conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_installs ("
        " id TEXT PRIMARY KEY,"
        " slug TEXT NOT NULL,"
        " provider TEXT NOT NULL,"
        " domain TEXT NOT NULL,"
        " admin_email TEXT NOT NULL,"
        " mode TEXT NOT NULL,"
        " status TEXT NOT NULL,"
        " config_json TEXT NOT NULL DEFAULT '{}',"
        " installed_at INTEGER NOT NULL,"
        " updated_at INTEGER NOT NULL,"
        " UNIQUE (slug, domain))"
    )
    return conn


def _row(r) -> dict:
    d = dict(r)
    d["config"] = json.loads(d.pop("config_json") or "{}")
    return d


def get_install(slug: str, iid: str) -> dict | None:
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM app_installs WHERE slug=? AND id=?",
                         (slug, iid)).fetchone()
        return _row(r) if r else None
    finally:
        conn.close()


def list_installs(slug: str, *, include_uninstalled: bool = False) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM app_installs WHERE slug=?"
                            " ORDER BY installed_at", (slug,)).fetchall()
    finally:
        conn.close()
    out = [_row(r) for r in rows]
    return out if include_uninstalled else [i for i in out if i["status"] != "uninstalled"]


def _upsert(slug: str, *, provider: str, domain: str, admin_email: str,
            mode: str) -> str:
    domain = (domain or "").strip().lower()
    if not _DOMAIN.match(domain):
        raise ValueError(f"{domain!r} is not a domain")
    now = int(time.time())
    conn = _conn()
    try:
        r = conn.execute("SELECT id FROM app_installs WHERE slug=? AND domain=?",
                         (slug, domain)).fetchone()
        if r:
            iid = r["id"]
            conn.execute("UPDATE app_installs SET admin_email=?, mode=?, provider=?,"
                         " status='active', updated_at=? WHERE id=?",
                         (admin_email.lower(), mode, provider, now, iid))
        else:
            iid = secrets.token_hex(8)
            conn.execute("INSERT INTO app_installs (id, slug, provider, domain,"
                         " admin_email, mode, status, config_json, installed_at,"
                         " updated_at) VALUES (?,?,?,?,?,?,'active','{}',?,?)",
                         (iid, slug, provider, domain, admin_email.lower(), mode,
                          now, now))
        conn.commit()
        return iid
    finally:
        conn.close()


def _set(slug: str, iid: str, **cols) -> None:
    cols["updated_at"] = int(time.time())
    sets = ", ".join(f"{k}=?" for k in cols)
    conn = _conn()
    try:
        conn.execute(f"UPDATE app_installs SET {sets} WHERE slug=? AND id=?",
                     (*cols.values(), slug, iid))
        conn.commit()
    finally:
        conn.close()


def record_oauth_install(slug: str, *, domain: str, admin_email: str,
                         refresh_token: str, scopes: list[str]) -> str:
    """Called by the consent callback once the installer is proven an admin."""
    iid = _upsert(slug, provider="google_workspace", domain=domain,
                  admin_email=admin_email, mode="oauth")
    _write_secret(_cred_path(slug, iid), {
        "mode": "oauth", "refresh_token": refresh_token, "scopes": list(scopes),
        "domain": domain, "admin_email": admin_email.lower(),
        "stored_at": int(time.time())})
    mirror(slug)
    return iid


def register_service_account(slug: str, *, domain: str, subject: str,
                             key_file: str, scopes: list[str],
                             config: dict | None = None) -> str:
    """An operator-registered tenant reached by domain-wide delegation (our
    own org, or a client who granted DWD instead of installing). ``key_file``
    is a FLAT file name already in the credentials directory — never a path,
    never key material."""
    if not _FLAT_FILE.match(key_file or "") or "/" in key_file:
        raise ValueError("key_file must be a flat .json file name in the credentials directory")
    if not (creds_dir() / key_file).exists():
        raise ValueError(f"no credential file {key_file}")
    for s in scopes:
        if not is_readonly_scope(s):
            raise ValueError(f"scope {s} is not read-only")
    iid = _upsert(slug, provider="google_workspace", domain=domain,
                  admin_email=subject, mode="dwd")
    _write_secret(_cred_path(slug, iid), {
        "mode": "dwd", "key_file": key_file, "subject": subject.lower(),
        "scopes": list(scopes), "domain": domain})
    if config is not None:
        set_config(slug, iid, config, ou_universe=None)
    mirror(slug)
    return iid


def credentials_for(slug: str, iid: str) -> dict | None:
    """The stored credential descriptor for an ACTIVE install (app-side use).

    oauth → {"mode","refresh_token","scopes","client_id","client_secret","token_uri"}
    dwd   → {"mode","key_path","subject","scopes"}
    """
    inst = get_install(slug, iid)
    if not inst or inst["status"] != "active":
        return None
    try:
        cred = json.loads(_cred_path(slug, iid).read_text())
    except (OSError, ValueError):
        return None
    if cred.get("mode") == "oauth":
        cli = load_client(slug)
        if not cli:
            return None
        cred.update(cli, token_uri=GOOGLE["token_uri"])
    elif cred.get("mode") == "dwd":
        cred["key_path"] = str(creds_dir() / cred["key_file"])
    return cred


# --- HTTP (one seam, so tests never reach Google) ----------------------------


class GoogleError(Exception):
    def __init__(self, status: int, body: dict | str):
        super().__init__(f"{status}: {body}")
        self.status, self.body = status, body


def _http(method: str, url: str, *, data: dict | None = None,
          token: str | None = None, timeout: int = 20) -> dict:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode() or "{}"
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "{}")
        except ValueError:
            payload = {}
        raise GoogleError(e.code, payload) from None


def exchange_code(slug: str, code: str, redirect_uri: str) -> dict:
    cli = load_client(slug) or {}
    return _http("POST", GOOGLE["token_uri"], data={
        "code": code, "client_id": cli.get("client_id"),
        "client_secret": cli.get("client_secret"),
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"})


def access_token(slug: str, iid: str) -> str:
    """A fresh access token for an oauth install. A refused refresh marks the
    install access_lost (the admin revoked us in their console) so the app
    reports it instead of failing silently every night."""
    cred = credentials_for(slug, iid)
    if not cred or cred.get("mode") != "oauth":
        raise ValueError("no active oauth credential for that install")
    try:
        tok = _http("POST", cred["token_uri"], data={
            "refresh_token": cred["refresh_token"], "client_id": cred["client_id"],
            "client_secret": cred["client_secret"], "grant_type": "refresh_token"})
    except GoogleError as e:
        if isinstance(e.body, dict) and e.body.get("error") in ("invalid_grant", "unauthorized_client"):
            mark_access_lost(slug, iid)
        raise
    return tok["access_token"]


def list_orgunits(token: str) -> list[str]:
    """Every OU path in the tenant ('/' included). Doubles as the admin proof."""
    body = _http("GET", GOOGLE["ou_list_uri"], token=token)
    paths = {"/"}
    for ou in body.get("organizationUnits") or []:
        p = ou.get("orgUnitPath")
        if isinstance(p, str) and p.startswith("/"):
            paths.add(p)
    return sorted(paths)


def mark_access_lost(slug: str, iid: str) -> None:
    _set(slug, iid, status="access_lost")
    mirror(slug)


# --- config -------------------------------------------------------------------


def clean_config(fields: list[dict], raw: dict, *,
                 ou_universe: list[str] | None) -> dict:
    """Validate submitted config against the record's declared fields.
    ``ou_universe`` is the tenant's live OU list; a chosen OU must be in it."""
    out: dict = {}
    for f in fields:
        k, t = f["key"], f["type"]
        v = raw.get(k)
        if t == "orgunits":
            vals = v if isinstance(v, list) else ([v] if v else [])
            vals = sorted({str(x).strip() for x in vals if str(x).strip()})
            if len(vals) > MAX_ORGUNITS:
                raise ValueError(f"{f.get('label') or k}: at most {MAX_ORGUNITS}")
            for p in vals:
                if not p.startswith("/") or (ou_universe is not None and p not in ou_universe):
                    raise ValueError(f"{p!r} is not an org unit in this Workspace")
            out[k] = vals
        elif t == "emails":
            if isinstance(v, list):
                items = v
            else:
                items = re.split(r"[\s,;]+", str(v or ""))
            vals = []
            for e in items:
                e = e.strip().lower()
                if not e:
                    continue
                if not _EMAIL.match(e):
                    raise ValueError(f"{e!r} is not an email address")
                if e not in vals:
                    vals.append(e)
            if len(vals) > MAX_EMAILS:
                raise ValueError(f"{f.get('label') or k}: at most {MAX_EMAILS} addresses")
            out[k] = vals
        else:
            s = str(v or "").strip()
            if len(s) > MAX_TEXT:
                raise ValueError(f"{f.get('label') or k}: at most {MAX_TEXT} characters")
            out[k] = s
        if f.get("required") and not out[k]:
            raise ValueError(f"{f.get('label') or k} is required")
    return out


def set_config(slug: str, iid: str, raw: dict, *,
               ou_universe: list[str] | None) -> dict:
    spec = _org_apps().get_spec(slug) or {}
    fields = (spec.get("install") or {}).get("config_fields") or []
    cfg = clean_config(fields, raw, ou_universe=ou_universe)
    _set(slug, iid, config_json=json.dumps(cfg))
    mirror(slug)
    return cfg


# --- uninstall ------------------------------------------------------------------


def google_token(path: Path) -> str:
    """The customer's Google token in this install file, or ''."""
    try:
        cred = json.loads(path.read_text())
        return str(cred.get("refresh_token") or "") if cred.get("mode") == "oauth" else ""
    except (OSError, ValueError, AttributeError):
        return ""


def _revoke(token: str) -> bool:
    """Does Google say this token no longer works?"""
    try:
        _http("POST", GOOGLE["revoke_uri"], data={"token": token})
        return True
    except GoogleError as e:       # already revoked on their side
        return isinstance(e.body, dict) and e.body.get("error") == "invalid_token"
    except Exception:  # noqa: BLE001 — any other failure is no confirmation either
        return False


_REVOKE_AGAIN_AFTER = (2, 15)


def revoke_all(slug: str, tokens: list[str]) -> None:
    """The app, or its customer, is gone and so are Neo's copies of ``tokens``, so what Google does
    not confirm after a few tries is told to the admins: only the customer can
    end it then."""
    left = [t for t in tokens if not _revoke(t)]
    for wait in _REVOKE_AGAIN_AFTER:
        if not left:
            return
        time.sleep(wait)
        left = [t for t in left if not _revoke(t)]
    if not left:
        return
    log.warning("app_installs: %s: Google did not confirm that %d of its "
                "%d customer tokens are revoked", slug, len(left), len(tokens))
    try:
        from neo.core import notify_user, self_improve
        from neo.core.paths import state_db_path
        from neo.core.storage import Store
        store = Store.system(Path(state_db_path()), reason="a deleted app's Google access")
        for who in self_improve.super_admin_emails(store):
            notify_user.persist_inapp(
                store, to_email=who, kind="blocked", ref=f"google-access:{slug}",
                title=f"Google access given to the app {slug} may still work",
                body=f"Google did not confirm that the access of {len(left)} customer(s) ended. Neo no "
                     "longer has it, but a copy, for example in a backup, could still work. Each "
                     "customer can end it in their Google account, under the apps with access.")
    except Exception:  # noqa: BLE001 — the warning above is already logged
        log.warning("app_installs: the admins could not be told", exc_info=True)


def uninstall(slug: str, iid: str) -> dict:
    """Revoke at Google (best effort), delete the token, purge the config."""
    inst = get_install(slug, iid)
    if not inst:
        raise ValueError("no such install")
    path = _cred_path(slug, iid)
    token = google_token(path)
    revoked = _revoke(token) if token else None
    if revoked is False:           # again in the background, then the admins hear of it
        threading.Thread(target=revoke_all, args=(slug, [token]), daemon=True).start()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    _set(slug, iid, status="uninstalled", config_json="{}")
    mirror(slug)
    return {"id": iid, "domain": inst["domain"], "revoked": revoked}


# --- the sanitised mirror the app's UI reads ------------------------------------


def mirror(slug: str) -> list[dict]:
    rows = [{"id": i["id"], "domain": i["domain"], "status": i["status"],
             "mode": i["mode"], "admin_email": i["admin_email"],
             "config": i["config"], "installed_at": i["installed_at"],
             "updated_at": i["updated_at"]}
            for i in list_installs(slug)]
    try:
        from neo.domain import app_ui
        app_ui.data_put(slug, MIRROR_KEY, json.dumps(rows), scope="shared",
                        viewer="system")
    except Exception:  # noqa: BLE001 — the table is the truth; the mirror is a view
        pass
    return rows
