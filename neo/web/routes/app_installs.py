"""Public install pages for a Neo app offered to OTHER organisations.

    GET  /install/{slug}            what the app reads, Install button
    GET  /install/{slug}/start      -> Google consent (read-only scopes)
    GET  /install/{slug}/callback   consent result: prove admin, store token
    GET  /install/{slug}/setup      pick what to monitor + report recipients
    POST /install/{slug}/setup      save it
    POST /install/{slug}/uninstall  revoke, delete token, purge config
    GET  /install/{slug}/privacy    privacy page generated from the record
    GET  /install/{slug}/terms      terms page

The installer is NOT a Neo user, so none of this rides Neo's session. Three
signed values carry the flow, each with its own salt:

* ``state`` (URL) + ``neo_install_nonce`` (cookie): the callback only accepts
  a consent this browser started, for this app, in the last 15 minutes.
* ``neo_install`` (cookie, 1h): binds the setup pages to ONE install id —
  an installer can configure their own tenant and nobody else's.
* ``csrf`` (hidden field): every POST also proves it came from our form.

Everything domain-side (scope guard, storage, revoke) is in
neo/domain/app_installs.py; this file is only the HTTP flow.
"""
from __future__ import annotations

import hmac
import html
import os
import secrets
import urllib.parse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()

STATE_MAX_AGE = 900
SESSION_MAX_AGE = 3600
NONCE_COOKIE = "neo_install_nonce"
SESSION_COOKIE = "neo_install"

SCOPE_TEXT = {
    "https://www.googleapis.com/auth/admin.directory.orgunit.readonly":
        "See your organisational unit (OU) tree",
    "https://www.googleapis.com/auth/admin.directory.device.chromeos.readonly":
        "See which ChromeOS devices are in each OU (serial, OU, status)",
    "https://www.googleapis.com/auth/chrome.management.policy.readonly":
        "See the Chrome policies applied to each OU",
    "https://www.googleapis.com/auth/admin.reports.audit.readonly":
        "See the admin audit log (who changed a setting, and when)",
    "https://www.googleapis.com/auth/userinfo.email":
        "See the email address of the admin who installs the app",
    "openid": "Confirm who you are",
}


def _inst():
    from neo.domain import app_installs
    return app_installs


def _ser(salt: str):
    from itsdangerous import URLSafeTimedSerializer
    from neo.core.config import signing_secret as _signing_secret
    secret = _signing_secret()
    return URLSafeTimedSerializer(secret, salt=salt)


def _origin(request: Request) -> str:
    from neo.web.oauth_state import public_origin
    return public_origin(request)


def _redirect_uri(request: Request, slug: str) -> str:
    return f"{_origin(request)}/install/{slug}/callback"


def _secure(request: Request) -> bool:
    return _origin(request).startswith("https://")


# --- rendering -------------------------------------------------------------------

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<style>
 :root {{ color-scheme: light dark; }}
 body {{ margin:0 auto; padding:2.5rem 1.25rem 4rem; max-width:44rem;
   font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
   color:#1a1a1a; background:#faf8f5; }}
 @media (prefers-color-scheme: dark) {{ body {{ color:#ededed; background:#0a0a0a; }} }}
 h1 {{ font-size:1.5rem; margin-bottom:.25rem; }}
 .muted {{ color:#6b7280; font-size:.9rem; }}
 .err {{ color:#b91c1c; }}
 .btn {{ display:inline-block; padding:.6rem 1.1rem; border-radius:8px; border:0;
   background:#550527; color:#fff; font-size:1rem; text-decoration:none; cursor:pointer; }}
 .btn.ghost {{ background:transparent; color:inherit; border:1px solid #9ca3af; }}
 .ou {{ display:block; padding:.15rem 0; }}
 fieldset {{ border:1px solid #d1d5db; border-radius:8px; margin:1rem 0; padding:.75rem 1rem;
   max-height:28rem; overflow:auto; }}
 textarea, input[type=text] {{ width:100%; box-sizing:border-box; font:inherit; padding:.4rem; }}
</style></head><body>
<h1>{title}</h1>
{body}
</body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    r = HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status)
    r.headers["Cache-Control"] = "no-store"
    r.headers["X-Frame-Options"] = "DENY"
    return r


def _not_found() -> HTMLResponse:
    return _page("Not found", "<p>There is no installable app here.</p>", 404)


def _problem(spec: dict, msg: str, status: int = 400) -> HTMLResponse:
    return _page(spec["display_name"], f'<p class="err">{html.escape(msg)}</p>'
                 '<p><a href="./">Start again</a></p>', status)


def _scope_list(spec: dict) -> str:
    items = "".join(f"<li>{html.escape(SCOPE_TEXT.get(s, s))}</li>"
                    for s in spec["scopes"])
    return f"<ul>{items}</ul>"


# --- landing + consent -------------------------------------------------------------


@router.get("/install/{slug}")
@router.get("/install/{slug}/")
def landing(slug: str, request: Request):
    spec = _inst().install_spec(slug)
    if not spec:
        return _not_found()
    desc = html.escape(spec.get("description") or "")
    body = (f"<p>{desc}</p>"
            "<p><b>This app is read-only.</b> If you install it, it will be able to:</p>"
            f"{_scope_list(spec)}"
            "<p>It cannot change any setting, device or user in your Workspace. "
            "After you sign in you choose exactly which OUs it monitors and who "
            "gets its daily report, and you can uninstall at any time.</p>"
            "<p>You need to be a Google Workspace administrator to install it.</p>"
            f'<p><a class="btn" href="/install/{slug}/start">Install with Google</a></p>'
            f'<p class="muted"><a href="/install/{slug}/privacy">Privacy</a> · '
            f'<a href="/install/{slug}/terms">Terms</a></p>')
    return _page(spec["display_name"], body)


@router.get("/install/{slug}/start")
def start(slug: str, request: Request):
    inst = _inst()
    spec = inst.install_spec(slug)
    if not spec:
        return _not_found()
    cli = inst.load_client(slug)
    nonce = secrets.token_urlsafe(24)
    state = _ser("neo-install-state").dumps([slug, nonce])
    scopes = list(dict.fromkeys(inst.GOOGLE["identity_scopes"] + spec["scopes"]))
    q = urllib.parse.urlencode({
        "client_id": cli["client_id"], "redirect_uri": _redirect_uri(request, slug),
        "response_type": "code", "scope": " ".join(scopes), "state": state,
        "access_type": "offline", "prompt": "consent select_account",
        "include_granted_scopes": "false"})
    r = RedirectResponse(f"{inst.GOOGLE['auth_uri']}?{q}", status_code=303)
    r.set_cookie(NONCE_COOKIE, nonce, max_age=STATE_MAX_AGE, httponly=True,
                 secure=_secure(request), samesite="lax", path=f"/install/{slug}")
    return r


@router.get("/install/{slug}/callback")
def callback(slug: str, request: Request):
    inst = _inst()
    spec = inst.install_spec(slug)
    if not spec:
        return _not_found()
    qp = request.query_params
    if qp.get("error"):
        return _problem(spec, "Google did not grant access "
                        f"({qp.get('error')}). Nothing was installed.")
    try:
        s_slug, nonce = _ser("neo-install-state").loads(
            qp.get("state") or "", max_age=STATE_MAX_AGE)
    except Exception:  # noqa: BLE001 — bad signature, expired, malformed
        return _problem(spec, "This sign-in link expired or was not started "
                        "here. Please start again.")
    cookie = request.cookies.get(NONCE_COOKIE) or ""
    if s_slug != slug or not cookie or not hmac.compare_digest(cookie, nonce):
        return _problem(spec, "This sign-in was not started in this browser. "
                        "Please start again.")
    try:
        tok = inst.exchange_code(slug, qp.get("code") or "", _redirect_uri(request, slug))
    except inst.GoogleError:
        return _problem(spec, "Google refused the sign-in code. Please start again.")
    granted = set((tok.get("scope") or "").split())
    missing = [s for s in spec["scopes"] if s not in granted]
    if missing:
        return _problem(spec, "Some read-only permissions were not granted, so "
                        "the app cannot work: " + ", ".join(
                            SCOPE_TEXT.get(m, m) for m in missing))
    if not tok.get("refresh_token"):
        return _problem(spec, "Google did not issue a lasting grant. Please start again.")
    try:
        who = inst._http("GET", inst.GOOGLE["userinfo_uri"], token=tok["access_token"])
    except inst.GoogleError:
        return _problem(spec, "Could not read who signed in. Please start again.")
    email = str(who.get("email") or "").lower()
    hd = str(who.get("hd") or "").lower()
    if not who.get("email_verified") or not hd or not email.endswith("@" + hd):
        return _problem(spec, "Please sign in with a Google Workspace "
                        "administrator account (not a personal Gmail account).", 403)
    try:
        inst.list_orgunits(tok["access_token"])
    except inst.GoogleError:
        return _problem(spec, f"{email} is not an administrator who can read the "
                        f"org units of {hd}. Ask a Workspace admin to install it.", 403)
    iid = inst.record_oauth_install(slug, domain=hd, admin_email=email,
                                    refresh_token=tok["refresh_token"],
                                    scopes=sorted(granted))
    r = RedirectResponse(f"/install/{slug}/setup", status_code=303)
    r.delete_cookie(NONCE_COOKIE, path=f"/install/{slug}")
    r.set_cookie(SESSION_COOKIE, _ser("neo-install-session").dumps([slug, iid, email]),
                 max_age=SESSION_MAX_AGE, httponly=True, secure=_secure(request),
                 samesite="lax", path=f"/install/{slug}")
    return r


# --- setup (the installer's own tenant only) ----------------------------------------


def _session(request: Request, slug: str):
    raw = request.cookies.get(SESSION_COOKIE) or ""
    try:
        _s_slug, iid, _email = _ser("neo-install-session").loads(raw, max_age=SESSION_MAX_AGE)
    except Exception:  # noqa: BLE001
        return None
    # get_install is keyed by (slug, id), so a cookie minted for one app
    # finds nothing under another; s_slug is not needed as a second check.
    rec = _inst().get_install(slug, iid)
    if not rec or rec["status"] != "active":
        return None
    return rec


def _csrf(iid: str) -> str:
    return _ser("neo-install-csrf").dumps(iid)


def _csrf_ok(value: str, iid: str) -> bool:
    try:
        return _ser("neo-install-csrf").loads(value or "", max_age=SESSION_MAX_AGE) == iid
    except Exception:  # noqa: BLE001
        return False


def _expired(spec: dict, slug: str) -> HTMLResponse:
    return _page(spec["display_name"], "<p>Your setup session has expired. "
                 f'<a href="/install/{slug}/start">Sign in again</a> to change '
                 "settings or uninstall.</p>", 401)


def _form(slug: str, spec: dict, rec: dict, ous: list[str], *, error: str = "",
          saved: bool = False) -> HTMLResponse:
    cfg = rec.get("config") or {}
    parts = []
    if saved:
        parts.append('<p><b>Saved.</b> Monitoring starts with the next nightly scan.</p>')
    if error:
        parts.append(f'<p class="err">{html.escape(error)}</p>')
    parts.append(f'<p class="muted">Installed for <b>{html.escape(rec["domain"])}</b> by '
                 f'{html.escape(rec["admin_email"])}.</p>')
    parts.append(f'<form method="post" action="/install/{slug}/setup">'
                 f'<input type="hidden" name="csrf" value="{_csrf(rec["id"])}">')
    for f in spec.get("config_fields") or []:
        k, label = f["key"], html.escape(f.get("label") or f["key"])
        help_ = f'<p class="muted">{html.escape(f["help"])}</p>' if f.get("help") else ""
        if f["type"] == "orgunits":
            chosen = set(cfg.get(k) or [])
            boxes = "".join(
                f'<label class="ou" style="padding-left:{(p.count("/") - (p != "/")) * 1.1:.1f}rem">'
                f'<input type="checkbox" name="{k}" value="{html.escape(p)}"'
                f'{" checked" if p in chosen else ""}> {html.escape(p)}</label>'
                for p in ous)
            parts.append(f"<fieldset><legend>{label}</legend>{help_}{boxes}</fieldset>")
        elif f["type"] == "emails":
            val = html.escape("\n".join(cfg.get(k) or []))
            parts.append(f"<p><label><b>{label}</b>{help_}"
                         f'<textarea name="{k}" rows="4" placeholder="one address per line">'
                         f"{val}</textarea></label></p>")
        else:
            parts.append(f'<p><label><b>{label}</b>{help_}<input type="text" name="{k}" '
                         f'value="{html.escape(str(cfg.get(k) or ""))}"></label></p>')
    parts.append('<p><button class="btn" type="submit">Save</button></p></form>')
    parts.append(f'<form method="post" action="/install/{slug}/uninstall" '
                 'onsubmit="return confirm(\'Uninstall and delete everything this app stored?\')">'
                 f'<input type="hidden" name="csrf" value="{_csrf(rec["id"])}">'
                 '<p><button class="btn ghost" type="submit">Uninstall</button></p></form>')
    status = 400 if error else 200
    return _page(spec["display_name"] + " setup", "".join(parts), status)


def _live_ous(slug: str, rec: dict) -> list[str]:
    inst = _inst()
    return inst.list_orgunits(inst.access_token(slug, rec["id"]))


@router.get("/install/{slug}/setup")
def setup_get(slug: str, request: Request):
    spec = _inst().install_spec(slug)
    if not spec:
        return _not_found()
    rec = _session(request, slug)
    if not rec:
        return _expired(spec, slug)
    try:
        ous = _live_ous(slug, rec)
    except Exception:  # noqa: BLE001
        return _problem(spec, "Could not read your org units right now. "
                        "Access may have been removed in your Admin console.", 502)
    return _form(slug, spec, rec, ous)


@router.post("/install/{slug}/setup")
async def setup_post(slug: str, request: Request):
    inst = _inst()
    spec = inst.install_spec(slug)
    if not spec:
        return _not_found()
    rec = _session(request, slug)
    if not rec:
        return _expired(spec, slug)
    form = await request.form()
    if not _csrf_ok(str(form.get("csrf") or ""), rec["id"]):
        return _problem(spec, "That form is stale. Reload the setup page.", 403)
    raw = {}
    for f in spec.get("config_fields") or []:
        raw[f["key"]] = (form.getlist(f["key"]) if f["type"] == "orgunits"
                         else form.get(f["key"]))
    try:
        ous = _live_ous(slug, rec)
    except Exception:  # noqa: BLE001
        return _problem(spec, "Could not read your org units right now.", 502)
    try:
        inst.set_config(slug, rec["id"], raw, ou_universe=ous)
    except ValueError as e:
        rec = dict(rec, config={k: v for k, v in raw.items()
                                if isinstance(v, list)})
        return _form(slug, spec, rec, ous, error=str(e))
    return _form(slug, spec, inst.get_install(slug, rec["id"]), ous, saved=True)


@router.post("/install/{slug}/uninstall")
async def uninstall(slug: str, request: Request):
    inst = _inst()
    spec = inst.install_spec(slug)
    if not spec:
        return _not_found()
    rec = _session(request, slug)
    if not rec:
        return _expired(spec, slug)
    form = await request.form()
    if not _csrf_ok(str(form.get("csrf") or ""), rec["id"]):
        return _problem(spec, "That form is stale. Reload the setup page.", 403)
    inst.uninstall(slug, rec["id"])
    r = _page(spec["display_name"],
              f"<p>Uninstalled for <b>{html.escape(rec['domain'])}</b>. Our access "
              "was revoked and the stored grant and your settings were deleted. "
              "If you also installed it from the Google Workspace Marketplace, "
              "remove it there too (Admin console → Apps → Google Workspace "
              "Marketplace apps).</p>")
    r.delete_cookie(SESSION_COOKIE, path=f"/install/{slug}")
    return r


# --- privacy + terms, generated from the record ---------------------------------------


def _operated_by(spec: dict) -> str:
    """The publisher line comes from the record (install.operator), never code."""
    op = spec.get("operator")
    return f'<p class="muted">Operated by {html.escape(op)}</p>' if op else ""


@router.get("/install/{slug}/privacy")
def privacy(slug: str):
    spec = _inst().install_spec(slug, require_client=False)
    if not spec:
        return _not_found()
    name = html.escape(spec["display_name"])
    contact = html.escape(spec.get("support_email") or "")
    use = html.escape(spec.get("data_use") or "")
    who = html.escape(spec.get("operator") or "the app's operator")
    body = (
        f"{_operated_by(spec)}"
        f"<h2>What {name} reads</h2>"
        "<p>Only what a Google Workspace administrator grants at install, all read-only:</p>"
        f"{_scope_list(spec)}"
        f"<h2>How it is used</h2><p>{use}</p>"
        "<p>Data is used only to provide the monitoring and the report the "
        "installing administrator configured. It is not sold, not used for "
        f"advertising, and not used to train AI models. People at {who} look "
        "at it only to provide support you ask for, for security purposes, or "
        "where the law requires.</p>"
        "<h2>Where it is kept</h2><p>Policy snapshots and the settings you choose "
        f"are kept on servers operated by {who}. The Google grant is "
        "stored in an access-controlled credential store, separate from the "
        "app's data.</p>"
        "<h2>Deleting it</h2><p>Uninstall from the app's setup page (or remove "
        "the app in your Admin console). Uninstalling revokes our access at "
        "Google, deletes the stored grant and your settings immediately, and "
        "removes stored snapshots for your domain within 30 days.</p>"
        "<p>Use and transfer of information received from Google APIs adheres "
        "to the <a href=\"https://developers.google.com/terms/api-services-user-data-policy\">"
        "Google API Services User Data Policy</a>, including the Limited Use "
        "requirements.</p>"
        + (f'<h2>Contact</h2><p><a href="mailto:{contact}">{contact}</a></p>' if contact else ""))
    return _page(f"{spec['display_name']} privacy policy", body)


@router.get("/install/{slug}/terms")
def terms(slug: str):
    spec = _inst().install_spec(slug, require_client=False)
    if not spec:
        return _not_found()
    name = html.escape(spec["display_name"])
    contact = html.escape(spec.get("support_email") or "")
    body = (
        f"{_operated_by(spec)}"
        f"<p>{name} is provided to Google Workspace administrators to monitor "
        "the configuration of their own organisation, read-only. By installing it "
        "you confirm you are authorised to grant that access for your organisation.</p>"
        "<p>The service is provided as is. Its findings are advisory: it never "
        "changes your settings, and you remain responsible for any change you make.</p>"
        "<p>You may uninstall at any time; see the privacy policy for what is "
        "deleted when you do. We may update these terms and will note the date "
        "of the change here.</p>"
        + (f'<p>Questions: <a href="mailto:{contact}">{contact}</a></p>' if contact else ""))
    return _page(f"{spec['display_name']} terms of service", body)


def register_router(app) -> None:
    app.include_router(router)
