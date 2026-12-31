"""Google Workspace admin operations for app ACTIONS, run by Neo as the viewer.

The executor half of neo.domain.app_actions (read that first). An app's UI
names an op and passes TARGETS — OU paths, device serials, policy values —
never an id, a URL or a credential. This module:

  1. loads the VIEWER's own credential (an OAuth authorized-user token, or a
     service-account key with a ``subject`` — the viewer's own admin address
     it acts as);
  2. checks every write target against the connection's scope (OU roots,
     device serials + their recorded origins) BEFORE any call;
  3. resolves the approved target to Google's id ITSELF and re-checks the
     canonical path Google returns (so a case/alias trick lands on the same
     check twice);
  4. on a dry run returns exactly the request it would send; otherwise sends
     it and reports what Google answered.

Reads (listing OUs, resolving policy, finding a device) are unscoped: the
rule is about what may CHANGE (Avery — "read-only listing is fine").

Model: an earlier admin script (a GAM-equivalent client), generalised so
the allowlist is per-connection data instead of constants.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from neo.domain.app_actions import _norm_ou, ou_within

SCOPES = ["https://www.googleapis.com/auth/admin.directory.orgunit",
          "https://www.googleapis.com/auth/admin.directory.device.chromeos",
          "https://www.googleapis.com/auth/chrome.management.policy"]
DIR = "https://admin.googleapis.com/admin/directory/v1/customer/my_customer"
POL = "https://chromepolicy.googleapis.com/v1/customers/my_customer"

OPS: dict[str, dict[str, str]] = {
    "orgunits.list": {"effect": "read"},
    "orgunits.get": {"effect": "read"},
    "devices.find": {"effect": "read"},
    "policies.resolve": {"effect": "read"},
    "orgunits.create": {"effect": "write"},
    "devices.move": {"effect": "write"},
    "policies.set": {"effect": "write"},
    "policies.inherit": {"effect": "write"},
}
MAX_POLICY_REQUESTS = 50


class ExecError(RuntimeError):
    """Google refused or failed (status + reason in the message)."""


class AuthError(ExecError):
    """The viewer's credential is unusable (401/invalid_grant) — reconnect."""


class ScopeError(ExecError):
    """A write target is outside the connection's scope."""


# --- credentials ------------------------------------------------------------


def load_credential(path: Path) -> dict:
    """{'kind', 'account', 'info'} from the viewer's token file, or ValueError
    with a reason a human can act on. Never returns the raw file to callers
    outside this module's session factory."""
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise ValueError("your connected credential could not be read — reconnect it") from None
    if not isinstance(d, dict):
        raise ValueError("your connected credential is not a Google credential")
    kj = d.get("key_json")
    if isinstance(kj, str):
        try:
            kj = json.loads(kj)
        except ValueError:
            kj = None
    sa = kj if isinstance(kj, dict) else (d if d.get("type") == "service_account" else None)
    if sa is not None:
        subject = next((d.get(k) for k in ("subject", "admin_email", "delegated_user")
                        if isinstance(d.get(k), str) and "@" in d.get(k)), None)
        if not subject:
            raise ValueError("this service-account key has no 'subject' (the admin "
                             "address it acts as) — reconnect with your own admin email")
        return {"kind": "service_account", "account": subject.strip().lower(), "info": sa}
    if d.get("refresh_token") or d.get("access_token") or d.get("token"):
        acct = next((d.get(k) for k in ("account", "email", "subject")
                     if isinstance(d.get(k), str) and "@" in d.get(k)), None)
        return {"kind": "oauth", "account": (acct or "").strip().lower() or None, "info": d}
    raise ValueError("your connected credential is not a Google admin credential "
                     "(no OAuth token or service-account key) — reconnect it")


_TOKEN_URI = "https://oauth2.googleapis.com/token"   # never the stored one: the key goes there


def _default_session(cred: dict):
    from google.auth.transport.requests import AuthorizedSession
    info = cred["info"]
    if cred["kind"] == "service_account":
        from google.oauth2 import service_account
        c = service_account.Credentials.from_service_account_info(
            {**info, "token_uri": _TOKEN_URI}, scopes=SCOPES, subject=cred["account"])
    else:
        from google.oauth2.credentials import Credentials
        c = Credentials(token=info.get("access_token") or info.get("token"),
                        refresh_token=info.get("refresh_token"),
                        token_uri=_TOKEN_URI,
                        client_id=info.get("client_id"),
                        client_secret=info.get("client_secret"))
    return AuthorizedSession(c)


# Tests swap this for a fake: (cred) -> object with .request(method, url, **kw)
session_factory: Callable[[dict], Any] = _default_session


class _Api:
    def __init__(self, cred: dict):
        self._s = session_factory(cred)

    def call(self, method: str, url: str, *, params=None, body=None, what: str = "",
             allow_404: bool = False):
        try:
            r = self._s.request(method, url, params=params, json=body, timeout=60)
        except Exception as e:  # noqa: BLE001 — refresh errors land here too
            msg = f"{what or url}: {type(e).__name__}: {e}"
            if "invalid_grant" in str(e) or "unauthorized_client" in str(e):
                raise AuthError(msg) from None
            raise ExecError(msg) from None
        status = getattr(r, "status_code", 0)
        if allow_404 and status == 404:
            return None
        try:
            data = r.json() if getattr(r, "content", b"") else {}
        except ValueError:
            data = {}
        if status == 401:
            raise AuthError(f"{what}: Google answered 401 — reconnect your account")
        if status >= 400:
            reason = ((data or {}).get("error") or {}).get("message") if isinstance(
                data, dict) else None
            raise ExecError(f"{what} failed ({status}): {reason or 'no detail'}")
        return data or {}


def _ou_url(path: str) -> str:
    return f"{DIR}/orgunits/{quote(_norm_ou(path).lstrip('/'), safe='/')}"


def _get_ou(api: _Api, path: str) -> dict | None:
    return api.call("GET", _ou_url(path), what=f"orgunits.get({path})", allow_404=True)


def _find_device(api: _Api, serial: str) -> dict | None:
    s = str(serial or "").strip().upper()
    r = api.call("GET", f"{DIR}/devices/chromeos",
                 params={"query": f"id:{s}", "projection": "BASIC", "maxResults": 10},
                 what="chromeosdevices.list")
    for d in r.get("chromeosdevices", []) or []:
        if (d.get("serialNumber") or "").upper() == s:
            return {"deviceId": d.get("deviceId"), "serial": d.get("serialNumber"),
                    "ou": d.get("orgUnitPath"), "status": d.get("status"),
                    "model": d.get("model"), "lastSync": d.get("lastSync")}
    return None


# --- the guard --------------------------------------------------------------


def require_ou(path: str, scope: dict | None, what: str) -> str:
    p = _norm_ou(path)
    roots = (scope or {}).get("ou_roots") or []
    if not any(ou_within(p, r) for r in roots):
        raise ScopeError(f"{what}: {p!r} is outside the OUs this connection may "
                         f"change ({roots or 'none'})")
    return p


def require_device(serial: str, scope: dict | None, what: str) -> str:
    s = str(serial or "").strip().upper()
    allowed = [x.upper() for x in (scope or {}).get("device_serials") or []]
    if s not in allowed:
        raise ScopeError(f"{what}: device {s!r} is not one this connection may "
                         f"change ({allowed or 'none'})")
    return s


def _target_of(api: _Api, path: str, scope: dict, what: str) -> tuple[str, str]:
    """(canonical path, 'orgunits/<id>') for an in-scope OU that exists. The
    path Google returns is re-checked: the id we write to is the one we
    approved, never one the app supplied."""
    p = require_ou(path, scope, what)
    ou = _get_ou(api, p)
    if not ou:
        raise ExecError(f"{what}: OU {p!r} does not exist")
    canon = ou.get("orgUnitPath") or p
    require_ou(canon, scope, what)
    oid = str(ou.get("orgUnitId") or "").removeprefix("id:")
    if not oid:
        raise ExecError(f"{what}: Google returned no id for {p!r}")
    return canon, f"orgunits/{oid}"


def _policy_values(params: dict) -> list[dict]:
    vals = params.get("values")
    if not isinstance(vals, list) or not vals or len(vals) > MAX_POLICY_REQUESTS:
        raise ValueError(f"'values' must be a list of 1-{MAX_POLICY_REQUESTS} "
                         "{schema, value} objects")
    out = []
    for v in vals:
        if not (isinstance(v, dict) and isinstance(v.get("schema"), str)
                and isinstance(v.get("value"), dict) and v["value"]):
            raise ValueError("each value needs a 'schema' string and a non-empty 'value' object")
        out.append(v)
    return out


def _additional_keys(v: dict) -> dict | None:
    ak = v.get("additional_target_keys")
    if ak is None:
        return None
    if not isinstance(ak, dict) or not all(isinstance(k, str) and isinstance(x, str)
                                           for k, x in ak.items()):
        raise ValueError("additional_target_keys must map strings to strings")
    return ak


# --- the ops ----------------------------------------------------------------


def execute(op: str, params: dict, *, cred: dict, scope: dict | None,
            dry_run: bool) -> dict:
    if op not in OPS:
        raise ValueError(f"unknown op {op!r}")
    params = params or {}
    effect = OPS[op]["effect"]
    if effect == "write" and not scope:
        raise ScopeError(f"{op}: this connection has no write scope")
    # Scope-check the requested targets BEFORE building a session: a refused
    # write never even authenticates.
    if op in ("orgunits.create", "policies.set", "policies.inherit"):
        require_ou(params.get("ou") or params.get("path") or "", scope, op)
    if op == "devices.move":
        require_device(params.get("serial"), scope, op)
    api = _Api(cred)

    if op == "orgunits.list":
        r = api.call("GET", f"{DIR}/orgunits",
                     params={"orgUnitPath": _norm_ou(params.get("parent") or "/"),
                             "type": "all"}, what="orgunits.list")
        return {"orgunits": [{"path": o.get("orgUnitPath"), "id": o.get("orgUnitId"),
                              "parent": o.get("parentOrgUnitPath"),
                              "description": o.get("description", "")}
                             for o in r.get("organizationUnits", []) or []]}
    if op == "orgunits.get":
        ou = _get_ou(api, params.get("path") or params.get("ou") or "")
        return {"orgunit": ou}
    if op == "devices.find":
        return {"device": _find_device(api, params.get("serial"))}
    if op == "policies.resolve":
        ou = _get_ou(api, params.get("ou") or "")
        if not ou:
            raise ExecError(f"OU {params.get('ou')!r} not found")
        target = "orgunits/" + str(ou.get("orgUnitId", "")).removeprefix("id:")
        out, token = [], None
        for _ in range(20):
            body = {"policySchemaFilter": str(params.get("filter") or "chrome.devices.*"),
                    "policyTargetKey": {"targetResource": target}, "pageSize": 1000}
            if token:
                body["pageToken"] = token
            r = api.call("POST", f"{POL}/policies:resolve", body=body,
                         what="policies.resolve")
            for p in r.get("resolvedPolicies", []) or []:
                src = (p.get("sourceKey") or {}).get("targetResource", "")
                out.append({"schema": (p.get("value") or {}).get("policySchema"),
                            "value": (p.get("value") or {}).get("value", {}),
                            "inherited_from": src, "set_here": src == target})
            token = r.get("nextPageToken")
            if not token:
                break
        return {"ou": ou.get("orgUnitPath"), "policies": out}

    if op == "orgunits.create":
        p = require_ou(params.get("path") or "", scope, op)
        parent, _, name = p.rpartition("/")
        parent = parent or "/"
        # (Its parent needs no check: the parent of an in-scope OU is either
        # in scope too or is the parent of a ROOT, and creating a root itself
        # is exactly what the scope allows.)
        existing = _get_ou(api, p)
        if existing:
            return {"op": op, "path": existing.get("orgUnitPath") or p, "exists": True,
                    "applied": False}
        body = {"name": name, "parentOrgUnitPath": parent,
                "description": str(params.get("description") or "")[:500]}
        if dry_run:
            return {"op": op, "dry_run": True, "request": body}
        r = api.call("POST", f"{DIR}/orgunits", body=body, what=f"orgunits.insert({p})")
        return {"op": op, "applied": True, "path": r.get("orgUnitPath"),
                "id": r.get("orgUnitId")}

    if op == "devices.move":
        s = require_device(params.get("serial"), scope, op)
        t = _norm_ou(params.get("ou") or "")
        origin = (scope.get("device_origins") or {}).get(s)
        back_home = bool(origin) and t.lower() == _norm_ou(origin).lower()
        if not back_home:
            require_ou(t, scope, op)
        dev = _find_device(api, s)
        if not dev:
            raise ExecError(f"device {s} not found")
        target = _get_ou(api, t)
        if not target:
            raise ExecError(f"target OU {t!r} does not exist")
        canon = target.get("orgUnitPath") or t
        if not back_home:
            require_ou(canon, scope, op)
        plan = {"op": op, "serial": s, "deviceId": dev["deviceId"], "from": dev["ou"],
                "to": canon}
        if (dev["ou"] or "").lower() == canon.lower():
            return {**plan, "noop": True, "applied": False}
        if dry_run:
            return {**plan, "dry_run": True}
        api.call("POST", f"{DIR}/devices/chromeos/moveDevicesToOu",
                 params={"orgUnitPath": canon}, body={"deviceIds": [dev["deviceId"]]},
                 what=f"moveDevicesToOu({s})")
        after = _find_device(api, s) or {}
        return {**plan, "applied": True, "verified_ou": after.get("ou"),
                "verified": (after.get("ou") or "").lower() == canon.lower()}

    if op == "policies.set":
        vals = _policy_values(params)
        canon, target = _target_of(api, params.get("ou") or "", scope, op)
        reqs = []
        for v in vals:
            ptk: dict = {"targetResource": target}
            ak = _additional_keys(v)
            if ak:
                ptk["additionalTargetKeys"] = ak
            mask = v.get("update_mask") or ",".join(sorted(v["value"].keys()))
            reqs.append({"policyTargetKey": ptk,
                         "policyValue": {"policySchema": v["schema"], "value": v["value"]},
                         "updateMask": str(mask)})
        if dry_run:
            return {"op": op, "dry_run": True, "ou": canon, "count": len(reqs),
                    "request": {"requests": reqs}}
        api.call("POST", f"{POL}/policies/orgunits:batchModify",
                 body={"requests": reqs}, what=f"batchModify({canon})")
        return {"op": op, "applied": True, "ou": canon, "count": len(reqs)}

    if op == "policies.inherit":
        schemas = params.get("schemas")
        if not isinstance(schemas, list) or not schemas or len(schemas) > MAX_POLICY_REQUESTS \
                or not all(isinstance(x, str) for x in schemas):
            raise ValueError("'schemas' must be a list of policy schema names")
        canon, target = _target_of(api, params.get("ou") or "", scope, op)
        reqs = [{"policyTargetKey": {"targetResource": target}, "policySchema": x}
                for x in schemas]
        if dry_run:
            return {"op": op, "dry_run": True, "ou": canon, "count": len(reqs),
                    "request": {"requests": reqs}}
        api.call("POST", f"{POL}/policies/orgunits:batchInherit",
                 body={"requests": reqs}, what=f"batchInherit({canon})")
        return {"op": op, "applied": True, "ou": canon, "count": len(reqs)}
    raise ValueError(f"unhandled op {op!r}")  # pragma: no cover
