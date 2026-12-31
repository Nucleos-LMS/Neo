"""End a sign-in at the service it came from, when somebody disconnects it.

Moving Neo's own file away stops Neo; the token in it still works for anybody
who has a copy. Where a service offers a way to cancel a token, the connection
says how in its ``revoke`` data and this module does it. No service is named
here. ``revoke`` holds:

  url           https address that cancels a token
  base_field    stored key whose https address replaces the host of ``url``
                (a service where every customer has an address of their own)
  token_fields  stored keys to cancel, longest-living first
                (default refresh_token, access_token); the first yes is enough
  auth          how Neo's app identifies itself: none | basic | form | bearer
  body          form | json | empty
  headers       extra fixed headers
  ok_field      answer field that must be true (services that say 200 to a no)
  whole_grant   cancelling one token ends EVERY token this service gave Neo's
                app for that account, so it is left alone while another saved
                connection still uses the same one
  manage_url    page where a person removes Neo by hand

A connection with only ``manage_url`` has no way for an app to do it.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.core.vendor_revoke")

KEYS = {"url", "base_field", "token_fields", "auth", "body", "headers", "ok_field",
        "whole_grant", "manage_url"}
AUTH = ("none", "basic", "form", "bearer")
BODY = ("form", "json", "empty")
TIMEOUT_S = 10
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")
_NOT_HEADERS = {"authorization", "cookie", "host", "content-length", "content-type",
                "transfer-encoding", "connection"}
#: The service says this token was over already. Only from its error field.
_OVER = {"invalid_token", "token_revoked", "token_expired", "account_inactive", "invalid_auth"}


def problems(block: Any, token_url: str = "") -> list[str]:
    """Why a record may not carry this ``revoke`` block ([] = fine)."""
    from neo.domain.org_apps import _url_problem
    if not isinstance(block, dict):
        return ["oauth.revoke must be an object"]
    errs = [f"oauth.revoke: unknown keys {sorted(set(block) - KEYS)}"] if set(block) - KEYS else []
    if not block.get("url") and not block.get("manage_url"):
        errs.append("oauth.revoke needs a url or a manage_url")
    for f in ("url", "manage_url"):
        if block.get(f) is not None:
            p = _url_problem(block[f], f"oauth.revoke.{f}")
            if p:
                errs.append(p)
    if block.get("url") and not errs and (urllib.parse.urlsplit(block["url"]).hostname
                                          != urllib.parse.urlsplit(str(token_url or "")).hostname):
        # That address is sent the token, so it is the one that gave it out.
        errs.append("oauth.revoke.url must be on the same host as oauth.token_url")
    tf = block.get("token_fields")
    if tf is not None and not (isinstance(tf, list) and 0 < len(tf) <= 4
                               and all(isinstance(x, str) and _IDENT.fullmatch(x) for x in tf)):
        errs.append("oauth.revoke.token_fields must be a list of 1-4 stored keys")
    for f in ("base_field", "ok_field"):
        if block.get(f) is not None and not (isinstance(block[f], str) and _IDENT.fullmatch(block[f])):
            errs.append(f"oauth.revoke.{f} must be a plain field name")
    if block.get("auth", "none") not in AUTH:
        errs.append(f"oauth.revoke.auth must be one of {list(AUTH)}")
    if block.get("body", "form") not in BODY:
        errs.append(f"oauth.revoke.body must be one of {list(BODY)}")
    if not isinstance(block.get("whole_grant", False), bool):
        errs.append("oauth.revoke.whole_grant must be true or false")
    h = block.get("headers")
    if h is not None and not (isinstance(h, dict) and len(h) <= 5 and all(
            isinstance(k, str) and _HEADER.fullmatch(k) and k.lower() not in _NOT_HEADERS
            and isinstance(v, str) and len(v) <= 200 and v.isprintable() for k, v in h.items())):
        errs.append("oauth.revoke.headers must be at most 5 plain headers, none of them a sign-in")
    return errs


def _me() -> str:
    from neo.core.connections import _brand
    return _brand()


def before(integration: Any) -> str:
    """What pressing Disconnect will do, for the page."""
    name, me = integration.display_name, _me()
    kept = f"{me} stops using it at once. The saved copy stays on this server for 30 days, then it is deleted."
    r = integration.revoke or {}
    if integration.revoke_fn or r.get("url"):
        return f"{kept} {me} also asks {name} to end its access."
    if integration.kind == "api_key":
        return f"{kept} The key itself keeps working until you delete it at {name}."
    return f"{kept} {name} may still list {me} until you remove it there."


def end_access(integration: Any, blobs: list[dict]) -> dict[str, Any]:
    """Cancel what ``blobs`` (the files just moved away) hold, at the service.

    Returns ``{"state", "message", "link"}``. state: ended | failed | kept |
    by_hand. Never raises: Neo's own half is already done."""
    name, me, r = integration.display_name, _me(), integration.revoke or {}
    link = r.get("manage_url") or integration.key_url
    if integration.revoke_fn or r.get("url"):
        states = []
        for blob in blobs:
            try:
                states.append(_one(integration, r, blob))
            except Exception as e:  # noqa: BLE001 - shown to the person as not done
                log.warning("%s: ending access failed (%s)", integration.slug, type(e).__name__)
                states.append("failed")
        if "failed" in states:
            return {"state": "failed", "link": link, "message":
                    f"Disconnected in {me}, but {name} did not confirm that {me}'s access has ended. "
                    f"Remove {me} at {name} yourself."}
        if "kept" in states:
            return {"state": "kept", "link": link, "message":
                    f"Disconnected in {me}. {me}'s access at {name} was not cancelled, because another "
                    f"connection here uses the same {name} account and would stop working."}
        if states:
            return {"state": "ended", "link": None, "message":
                    f"Disconnected. {name} has ended {me}'s access."}
    if integration.kind == "api_key":
        return {"state": "by_hand", "link": link, "message":
                f"Disconnected in {me}. The key still works at {name} until you delete it there."}
    return {"state": "by_hand", "link": link, "message":
            f"Disconnected in {me}. To end the access at {name} as well, remove {me} in your {name} account."}


def _one(integration: Any, r: dict, blob: dict) -> str:
    if integration.revoke_fn:
        return "ended" if integration.revoke_fn(blob) else "failed"
    tokens = list(dict.fromkeys(
        str(blob[f]) for f in r.get("token_fields") or ("refresh_token", "access_token") if blob.get(f)))
    if not tokens:
        return "failed"
    if _still_used(tokens, blob, r):
        return "kept"
    client = _client(integration, blob)
    for t in tokens:
        state = _cancel(r, blob, client, t)
        if state != "over":
            return state
    return "ended"


def _client(integration: Any, blob: dict) -> tuple[str, str]:
    if blob.get("client_id") and blob.get("client_secret"):
        return str(blob["client_id"]), str(blob["client_secret"])
    from neo.core.integrations_registry import creds_dir
    cfg = _read(creds_dir() / integration.oauth_client_file) if integration.oauth_client_file else {}
    for wrap in ("web", "installed"):
        if isinstance(cfg.get(wrap), dict):
            cfg = cfg[wrap]
    return str(blob.get("client_id") or cfg.get("client_id") or ""), str(cfg.get("client_secret") or "")


def _cancel(r: dict, blob: dict, client: tuple[str, str], token: str) -> str:
    """ended | over (it was no longer valid) | failed"""
    from neo.core import public_http
    url = r["url"]
    if r.get("base_field"):
        base = urllib.parse.urlsplit(str(blob.get(r["base_field"]) or ""))
        if base.scheme != "https" or not base.hostname or base.username:
            return "failed"
        url = urllib.parse.urlunsplit(("https", base.netloc, urllib.parse.urlsplit(url).path, "", ""))
    headers = {"Accept": "application/json", **(r.get("headers") or {})}
    fields = {"token": token}
    auth = r.get("auth", "none")
    if auth in ("basic", "form") and not client[0]:
        return "failed"
    if auth == "basic":
        pair = ":".join(urllib.parse.quote(x, safe="") for x in client)
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    elif auth == "form":
        fields["client_id"] = client[0]
        if client[1]:
            fields["client_secret"] = client[1]
    elif auth == "bearer":
        headers["Authorization"] = f"Bearer {token}"
        fields = {}
    body: bytes | None = b""
    if r.get("body", "form") == "json":
        headers["Content-Type"] = "application/json"
        body = json.dumps(fields).encode()
    elif r.get("body", "form") == "form":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(fields).encode()
    status, raw = public_http.request("POST", url, headers, body, timeout=TIMEOUT_S)
    try:
        said = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        said = {}
    said = said if isinstance(said, dict) else {}
    err = said.get("error") if isinstance(said.get("error"), str) else said.get("code")
    if err in _OVER:
        return "over"
    if 200 <= status < 300 and not (r.get("ok_field") and said.get(r["ok_field"]) is not True):
        return "ended"
    log.warning("vendor_revoke: %s answered %s", urllib.parse.urlsplit(url).hostname, status)
    return "failed"


def _read(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _who(blob: dict) -> str:
    return str(blob.get("account") or blob.get("email") or "").strip().lower()


def _still_used(tokens: list[str], blob: dict, r: dict) -> bool:
    """Another saved connection would stop working. Its file is read, not
    trusted to say so: the same token, or (whole_grant) the same app and
    account. An account nobody wrote down counts as the same one."""
    from neo.core import integrations_registry as reg
    base = reg.creds_dir()
    siblings = {i.token_file for i in reg.all_integrations()
                if i.token_file and (i.revoke or {}).get("url") == r["url"]} if r.get("whole_grant") else set()
    for f in [*base.glob("*.json"), *(base / "users").glob("**/*.json")]:
        other = _read(f)
        theirs = {str(other[k]) for k in ("refresh_token", "access_token", "user_token") if other.get(k)}
        if theirs & set(tokens):
            return True
        if not r.get("whole_grant") or not theirs:
            continue
        a, b = blob.get("client_id"), other.get("client_id")
        same_app = a == b if a and b else (
            f.name in siblings or bool(blob.get("token_uri")) and other.get("token_uri") == blob["token_uri"])
        if same_app and (not _who(other) or not _who(blob) or _who(other) == _who(blob)):
            return True
    return False
