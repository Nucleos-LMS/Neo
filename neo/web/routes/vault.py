"""The web app vault routes — the HUMAN channel for Neo's credential vault.

Two surfaces over the same ``neo.core.vault`` store:

1. The legacy server-rendered ``/vault`` page (add + delete, redacted view).
2. The JSON ``/api/vault`` layer behind the Neo app's Settings → Vault
   password manager (browse / search / add / edit / delete / reveal).

Secrets travel browser↔server only. The REVEAL endpoint returns plaintext to
the signed-in OWNER's own browser — the password-manager "eye"/copy button —
which is a pure server→browser hop: the language model is never in that loop,
and reveals are audit-logged (ids only, never values).

Ownership: every entry belongs to the user who stored it; the API never
lists, edits, or reveals anyone else's (a guessed id 404s). Legacy entries
with no recorded owner belong to the primary user — same rule as NULL-owner
tasks.

Sharing: the owner may share an entry with org members or org
groups (``neo.core.vault_shares``). A viewer may LIST it (``shared: true``,
``shared_by``), reveal it in their own browser, read its OTP and use it in an
explicit vault fill/sign-in. Everything that WRITES — edit, delete, add-site,
share/unshare — stays owner-only (``_own_entry``); reads go through
``_visible_entry``.

Backs onto ``neo.core.vault``. The HTML form keeps the single-use CSRF
discipline of routes/integrations.py; the JSON layer rides the same-origin
session cookie exactly like the rest of ``/api`` (see routes/api.py header).
"""
from __future__ import annotations

import logging
import secrets
import sys
import time
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .auth import _user_from_session


log = logging.getLogger("neo.web.vault")
router = APIRouter()
api = APIRouter(prefix="/api/vault")


def _vault_module():
    """Lazy-import so the vault module stays out of the web app's import graph
    (mirrors routes/integrations.py) and tests can monkeypatch it."""
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core import vault  # noqa: WPS433

    return vault


def _canonical_user(request: Request) -> str | None:
    user = request.session.get("user") or {}
    email = user.get("email")
    return email.strip().lower() if email else None


def _is_primary(email: str | None) -> bool:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from neo.core import connections  # noqa: WPS433

        return connections.is_primary(email)
    except Exception:
        return True


def _viewer_is_primary(request: Request) -> bool:
    return _is_primary(_canonical_user(request))


def _get_csrf(request: Request) -> str:
    tok = request.session.get("vault_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["vault_csrf"] = tok
    return tok


def _csrf_ok(request: Request, posted: str | None) -> bool:
    expected = request.session.get("vault_csrf")
    return bool(expected and posted and secrets.compare_digest(expected, posted))


@router.get("/vault", response_class=HTMLResponse)
def vault_view(request: Request):
    if not request.session.get("user"):
        return RedirectResponse("/login", status_code=302)
    vault = _vault_module()
    provisioned = vault.is_provisioned()
    email = _canonical_user(request)
    entries = (
        vault.list_entries(owner=email, owner_is_primary=_is_primary(email))
        if provisioned else []
    )
    flash = request.session.pop("vault_flash", None)
    return request.app.state.templates.TemplateResponse(
        request,
        "vault.html",
        {
            "user": request.session["user"],
            "provisioned": provisioned,
            "setup_command": vault.setup_command(),
            "entries": entries,
            "csrf": _get_csrf(request),
            "flash": flash,
            "viewer_is_primary": _viewer_is_primary(request),
            "can_import": provisioned and not _is_guest(request, email),
            "import_max_mb": IMPORT_MAX_BYTES // (1024 * 1024),
            "import_formats": import_format_choices(),
        },
    )


@router.post("/vault/add", response_class=HTMLResponse)
def vault_add(
    request: Request,
    csrf_token: str = Form(...),
    kind: str = Form(...),
    label: str = Form(...),
    url: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    totp_secret: str = Form(""),
    cardholder: str = Form(""),
    card_number: str = Form(""),
    brand: str = Form(""),
    exp_month: str = Form(""),
    exp_year: str = Form(""),
    cvv: str = Form(""),
    billing_zip: str = Form(""),
    note: str = Form(""),
):
    if not request.session.get("user"):
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token) or not _viewer_is_primary(request):
        request.session["vault_flash"] = "Not authorized."
        return RedirectResponse("/vault", status_code=303)
    vault = _vault_module()
    try:
        vault.add_entry(
            label, kind, url=url, username=username, password=password,
            totp_secret=totp_secret, cardholder=cardholder,
            card_number=card_number, brand=brand, exp_month=exp_month,
            exp_year=exp_year, cvv=cvv, billing_zip=billing_zip, note=note,
            owner=_canonical_user(request) or "",
        )
        request.session["vault_flash"] = f"Saved {label}."
    except vault.VaultDisabled:
        request.session["vault_flash"] = (
            "The vault is not on yet. On the server, run: "
            + vault.setup_command()
        )
    except Exception as e:  # noqa: BLE001
        log.warning("vault add failed: %s", e)
        request.session["vault_flash"] = f"Couldn't save: {e}"
    return RedirectResponse("/vault", status_code=303)


@router.post("/vault/{entry_id}/delete", response_class=HTMLResponse)
def vault_delete(request: Request, entry_id: str, csrf_token: str = Form(...)):
    if not request.session.get("user"):
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token) or not _viewer_is_primary(request):
        request.session["vault_flash"] = "Not authorized."
        return RedirectResponse("/vault", status_code=303)
    vault = _vault_module()
    try:
        email = _canonical_user(request) or ""
        e = vault.get_entry_safe(entry_id)
        owned = e and vault.owned_by(e, email, owner_is_primary=_is_primary(email))
        removed = vault.delete_entry(entry_id) if owned else False
        request.session["vault_flash"] = "Removed." if removed else "No such entry."
    except Exception as e:  # noqa: BLE001
        request.session["vault_flash"] = f"Couldn't remove: {e}"
    return RedirectResponse("/vault", status_code=303)


# ---------------------------------------------------------------------------
# POST /vault/import: password-manager export upload.
#
# One upload box for every supported manager (Bitwarden, LastPass, Apple
# Passwords, Chrome and the Chromium family, 1Password, Firefox, Dashlane,
# Keeper, NordPass, Proton Pass, RoboForm, Enpass, KeePass). The format is
# auto-detected from the file; the optional "format" field overrides it.
#
# Bitwarden is end-to-end encrypted, so the human exports their own vault and
# uploads the file HERE, on a page only a signed-in human reaches. The body is
# read into memory under a hard cap and parsed without ever touching disk
# (Starlette's multipart parser normally spools uploads over 1 MB to a temp
# file, so the spool threshold is raised above the cap). Entries are written
# to the uploader's OWN part of the vault only. Nothing about the content is
# logged: counts and the owner, never a label, username or value.
# ---------------------------------------------------------------------------

IMPORT_MAX_BYTES = 5 * 1024 * 1024
_IMPORT_BODY_SLACK = 64 * 1024  # multipart boundaries + the CSRF field


class _InMemoryMultiPart(MultiPartParser):
    spool_max_size = IMPORT_MAX_BYTES + _IMPORT_BODY_SLACK + 1  # never rolls to disk


def _is_guest(request: Request, email: str | None) -> bool:
    if not email:
        return True
    try:
        user = request.app.state.store.get_user(email) or {}
    except Exception:  # noqa: BLE001
        return False
    return (user.get("role") or "").strip().lower() == "guest"


def _upload_name(upload: UploadFile) -> str:
    """The upload's base filename: only its extension feeds detection."""
    return (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1][:200]


def import_format_choices() -> list[tuple[str, str]]:
    """(value, label) pairs for the "Exported from" override menu."""
    from neo.core import vault_import as vi  # noqa: WPS433
    out = [(vi.SOURCE, "Bitwarden (.json or .csv)"), (vi.LASTPASS, "LastPass (.csv)")]
    out += [(k, f.label) for k, f in vi.MANAGERS.items()
            if f.source not in (vi.SOURCE, vi.LASTPASS)]
    return out


def _import_page(request: Request, *, status: int = 200, error: str = "",
                 report=None) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request,
        "vault_import.html",
        {"user": request.session.get("user"), "error": error, "report": report,
         "import_max_mb": IMPORT_MAX_BYTES // (1024 * 1024)},
        status_code=status,
    )


@router.post("/vault/import", response_class=HTMLResponse)
async def vault_import(request: Request):
    if not request.session.get("user"):
        return RedirectResponse("/login", status_code=302)
    email = _canonical_user(request)
    if _is_guest(request, email):
        return _import_page(request, status=403, error=(
            "You have guest access, so there is no credential vault for you."))
    if not (request.headers.get("content-type") or "").startswith("multipart/form-data"):
        return _import_page(request, status=400, error="Upload the export file with the form.")
    limit = IMPORT_MAX_BYTES + _IMPORT_BODY_SLACK
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    too_big = (f"That file is over {IMPORT_MAX_BYTES // (1024 * 1024)} MB. "
               "An export is usually far smaller; check you picked "
               "the right file.")
    if declared > limit:
        return _import_page(request, status=413, error=too_big)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return _import_page(request, status=413, error=too_big)

    async def _once():
        yield bytes(body)

    try:
        form = await _InMemoryMultiPart(
            request.headers, _once(), max_files=1, max_fields=4,
        ).parse()
    except MultiPartException:
        return _import_page(request, status=400, error="Couldn't read that upload.")
    finally:
        body.clear()
    if not _csrf_ok(request, str(form.get("csrf_token") or "")):
        return _import_page(request, status=403,
                            error="Not authorized (reload the vault page and try again).")
    upload = form.get("export_file")
    if not isinstance(upload, UploadFile):
        return _import_page(request, status=400, error="Choose your export file first.")
    fmt = str(form.get("format") or "auto")
    data = await upload.read()
    await upload.close()
    if len(data) > IMPORT_MAX_BYTES:
        return _import_page(request, status=413, error=too_big)
    vault = _vault_module()
    from neo.core import vault_import as vi  # noqa: WPS433

    try:
        report = await run_in_threadpool(
            vi.import_export, data, email or "",
            owner_is_primary=_is_primary(email), fmt=fmt,
            filename=_upload_name(upload),
        )
    except vi.ImportRejected as e:
        return _import_page(request, status=400, error=str(e))
    except vault.VaultDisabled:
        return _import_page(request, status=503, error=(
            "The vault is not on yet. On the server, run: "
            + vault.setup_command()))
    except Exception as e:  # noqa: BLE001
        # Type only: a message could quote file content.
        log.warning("vault import failed for %s: %s", email, type(e).__name__)
        return _import_page(request, status=500, error=(
            "The import stopped partway. Nothing was deleted; uploading the "
            "same file again picks up where it left off."))
    log.info("vault import by %s (%s): %s skipped=%s", email, report.fmt,
             report.counts(), dict(report.skipped))
    return _import_page(request, report=report)


# ---------------------------------------------------------------------------
# JSON /api/vault — the Settings → Vault password manager in the Neo app.
#
# Session-cookie auth like the rest of /api (401 JSON, never a login redirect).
# Everything is scoped to the signed-in user's OWN entries; a guessed id on
# someone else's entry 404s rather than acting.
# ---------------------------------------------------------------------------

# Writable fields a PATCH/POST may touch. Secret ones get keep-vs-clear
# semantics on PATCH: "" means "left blank in the form, keep what's stored";
# an explicit null clears it. Non-secret fields apply verbatim.
_EDITABLE_FIELDS = frozenset({
    "label", "url", "username", "password", "totp_secret",
    "card_number", "brand", "exp_month", "exp_year", "cvv",
    "cardholder", "billing_zip", "note",
})
_SECRET_FIELDS = frozenset({"password", "totp_secret", "card_number", "cvv", "note"})


def _api_email(request: Request) -> str | None:
    user = _user_from_session(request)
    if not user:
        return None
    email = (user.get("email") or "").strip().lower()
    return email or None


def _actor(request: Request) -> tuple[str | None, JSONResponse | None]:
    """``(email, refusal)`` — the ONE gate every /api/vault endpoint runs.

    One resolver rather than a repeated pair of checks, so the auth and the
    guest rules can't drift apart between endpoints.

    Guests (external collaborators invited into a shared thread) get no
    vault at all. That is the same line ``connections.py`` draws for org
    credentials: this instance's Neo works for the org, and a guest who
    can't be granted a credential has no business storing one here either.
    """
    email = _api_email(request)
    if not email:
        return None, _unauth()
    user = request.app.state.store.get_user(email) or {}
    if (user.get("role") or "").strip().lower() == "guest":
        return email, JSONResponse(
            {
                "error": "guest_no_vault",
                "detail": "You have guest access, so there is no "
                          "credential vault for you. Ask the person who "
                          "invited you if you need this.",
            },
            status_code=403,
        )
    return email, None


def _is_turn(request: Request) -> bool:
    """True when this request's identity came from an X-Neo-Turn-Token (the
    loopback turn-auth middleware), not from a person's signed-in browser.

    The middleware marks the session user it injects (``turn_auth.
    INJECTED_MARK`` / provider ``turn-token``). Read both: either alone is
    enough to refuse, so a future rename of one cannot open the door."""
    try:
        from neo.web.turn_auth import INJECTED_MARK  # noqa: WPS433
    except Exception:  # noqa: BLE001
        INJECTED_MARK = "_turn_token"
    user = request.session.get("user") or {}
    return user.get(INJECTED_MARK) is not None or user.get("provider") == "turn-token"


def _human_only(request: Request) -> JSONResponse | None:
    """Refusal for anything that hands PLAINTEXT back (reveal): a turn token
    signs a model-driven process in as its requester, and the model must
    never see a password. Only the person's own browser session may reveal."""
    if _is_turn(request):
        log.warning("vault reveal refused: turn token on %s", request.url.path)
        return JSONResponse(
            {"error": "human_only",
             "detail": "Secrets are shown only in your own signed-in browser."},
            status_code=403,
        )
    return None


def _tap_only(request: Request, what: str) -> JSONResponse | None:
    """Refusal for a vault change that WIDENS where a secret goes:
    sharing an entry, or changing the sites it fills on. A turn token is
    a model-driven process; widening is the owner's own tap in the browser."""
    if _is_turn(request):
        log.warning("vault %s refused: turn token on %s", what, request.url.path)
        return JSONResponse(
            {"error": "needs_human_tap",
             "detail": "Sharing an entry or changing its sites needs your own tap."},
            status_code=403,
        )
    return None


# PATCH keys that change WHERE an entry fills: only a human may move them.
_SITE_FIELDS = frozenset({"url", "urls", "sites"})


def _unauth() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


def _not_found() -> JSONResponse:
    return JSONResponse({"error": "not_found"}, status_code=404)


def _not_provisioned() -> JSONResponse:
    return JSONResponse(
        {
            "error": "vault_not_provisioned",
            "detail": "The vault is not on yet. On the server, run: "
                      + _vault_module().setup_command(),
        },
        status_code=503,
    )


def _own_entry(vault, entry_id: str, email: str) -> dict | None:
    """The redacted entry IF it belongs to this user, else None (404s)."""
    e = vault.get_entry_safe(entry_id)
    if not e or not vault.owned_by(e, email, owner_is_primary=_is_primary(email)):
        return None
    return e


def _shares():
    from neo.core import vault_shares  # noqa: WPS433
    return vault_shares


def _visible_entry(vault, entry_id: str, email: str) -> dict | None:
    """The redacted entry IF this user may READ it: owner, or shared with
    them directly / via a group they are in now. Shared entries come back
    marked ``shared: True`` + ``shared_by``. Never use for a write."""
    own = _own_entry(vault, entry_id, email)
    if own is not None:
        return own
    e = vault.get_entry_safe(entry_id)
    if not e or not _shares().can_view(e, email, is_primary=_is_primary(email)):
        return None
    return {**e, "shared": True, "shared_by": (e.get("owner") or "").strip().lower()}


@api.get("")
async def api_vault_list(request: Request):
    # user row + vault + shares are all SQLite: one hop to the threadpool
    # instead of reading them on the event loop.
    return await run_in_threadpool(_vault_list_sync, request)


def _vault_list_sync(request: Request):
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return JSONResponse({"provisioned": False, "entries": [],
                             "setup_command": vault.setup_command()})
    entries = vault.list_entries(owner=email, owner_is_primary=_is_primary(email))
    mine = {str(e.get("id")) for e in entries}
    try:
        shared_ids = _shares().shared_entry_ids_for(email) - mine
    except Exception as e:  # noqa: BLE001 — sharing broken must not hide MY vault
        log.warning("vault list: shared lookup failed for %s: %s", email, e)
        shared_ids = set()
    for sid in sorted(shared_ids):
        se = _visible_entry(vault, sid, email)
        if se is not None and se.get("shared"):
            entries.append(se)
    return JSONResponse({"provisioned": True, "entries": entries})


@api.post("")
async def api_vault_create(request: Request):
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    kind = str(payload.get("kind") or "login")
    label = str(payload.get("label") or "")
    fields = {
        k: str(payload.get(k) or "")
        for k in _EDITABLE_FIELDS - {"label"}
        if payload.get(k) is not None
    }
    try:
        entry = vault.add_entry(label, kind, owner=email, **fields)
    except vault.VaultError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "entry": entry})


@api.patch("/{entry_id}")
async def api_vault_update(entry_id: str, request: Request):
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    if _own_entry(vault, entry_id, email) is None:
        return _not_found()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if _SITE_FIELDS & set(payload.keys()):
        tap = _tap_only(request, "site change")
        if tap:
            return tap
    fields: dict = {}
    for k in _EDITABLE_FIELDS & set(payload.keys()):
        v = payload[k]
        if k in _SECRET_FIELDS:
            if v is None:
                fields[k] = ""        # explicit null = clear the secret
            elif str(v) != "":
                fields[k] = str(v)    # "" = form left blank, keep stored value
        else:
            fields[k] = str(v or "")
    if "label" in fields and not fields["label"].strip():
        return JSONResponse({"error": "label is required"}, status_code=400)
    try:
        entry = vault.update_entry(entry_id, **fields)
    except vault.VaultError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "entry": entry})


@api.post("/{entry_id}/sites")
async def api_vault_add_site(entry_id: str, request: Request):
    """"Use <entry> on <host> from now on" (the pane's inline
    prompt). Owner-only like every route here — a guessed or someone
    else's id 404s. Stores the ORIGIN only, never a second copy of a host,
    and answers with the redacted entry: no secret ever rides back."""
    tap = _tap_only(request, "add site")
    if tap:
        return tap
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    if _own_entry(vault, entry_id, email) is None:
        return _not_found()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    try:
        entry, added = vault.add_site(entry_id, str((payload or {}).get("url") or ""))
    except vault.VaultError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    log.info("vault add-site: entry %s by %s (added=%s)", entry_id, email, added)
    return JSONResponse({"ok": True, "added": added, "entry": entry})


@api.delete("/{entry_id}")
async def api_vault_delete(entry_id: str, request: Request):
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    if _own_entry(vault, entry_id, email) is None:
        return _not_found()
    vault.delete_entry(entry_id)
    try:
        _shares().forget_entry(entry_id)
    except Exception as e:  # noqa: BLE001
        log.warning("vault delete: share cleanup failed for %s: %s", entry_id, e)
    return JSONResponse({"ok": True})


@api.get("/{entry_id}/otp")
async def api_vault_otp(entry_id: str, request: Request):
    """Current TOTP code for one of the requester's OWN login entries — the
    live authenticator readout behind the vault card's refreshing code.

    Returns only the EPHEMERAL 6-digit code (it rolls every ``period``
    seconds) plus how long it has left; the stored seed never rides along.
    Same trust boundary as reveal: owner-only, a guessed id 404s, and the
    response is never cached. GET because the open card polls it each time
    the code rolls."""
    email, refusal = _actor(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    entry = _visible_entry(vault, entry_id, email)
    if entry is None:
        return _not_found()
    if not entry.get("has_totp"):
        return JSONResponse(
            {"error": "no_totp",
             "detail": "This entry has no authenticator (TOTP) seed."},
            status_code=400,
        )
    try:
        code = vault.totp_now(entry_id)
    except vault.VaultError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    period = 30
    return JSONResponse(
        {
            "ok": True,
            "code": code,
            "period": period,
            "expires_in": period - (int(time.time()) % period),
        },
        headers={"Cache-Control": "no-store"},
    )


@api.post("/{entry_id}/reveal")
async def api_vault_reveal(entry_id: str, request: Request):
    """Plaintext of ONE entry the requester owns or was shared, straight to their
    browser (the eye / copy button). Never cached, never logged beyond the
    id, and never routed through the model — this response goes only to the
    authenticated owner's client."""
    email, refusal = _actor(request)
    if refusal:
        return refusal
    refusal = _human_only(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    visible = _visible_entry(vault, entry_id, email)
    if visible is None:
        return _not_found()
    # A passkey's private key never reaches any client, the owner's own
    # included: only the pane's virtual authenticator holds it.
    entry = vault.client_view(vault.reveal(entry_id))
    log.info("vault reveal: entry %s by %s%s", entry_id, email,
             " (shared)" if visible.get("shared") else "")  # ids only
    return JSONResponse(
        {"ok": True, "entry": entry},
        headers={"Cache-Control": "no-store"},
    )


@api.post("/{entry_id}/passkey-auto")
async def api_vault_passkey_auto(entry_id: str, request: Request):
    """The owner's "let Neo use this passkey automatically" switch.
    Body {"on": bool}. OWNER only (a shared viewer or a guessed id
    404s) and HUMAN only: a turn token cannot grant itself standing use of a
    passkey. Without it, a session browser installs the passkey only when a
    step names that exact entry (pane_act passkey_use / pane_pilot)."""
    email, refusal = _actor(request)
    if refusal:
        return refusal
    refusal = _human_only(request)
    if refusal:
        return refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return _not_provisioned()
    own = _own_entry(vault, entry_id, email)
    if own is None or own.get("kind") != "passkey":
        return _not_found()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    entry = vault.set_passkey_auto_use(entry_id, bool((payload or {}).get("on")))
    log.info("vault passkey auto_use=%s: entry %s by %s", entry.get("auto_use"),
             entry_id, email)  # ids only
    return JSONResponse({"ok": True, "entry": entry})


# ---------------------------------------------------------------------------
# Sharing — /api/vault/{id}/share(s). OWNER only (a viewer or a guessed id
# 404s). A turn token signed in as the owner may share: sharing hands back no
# plaintext. Body: {"email": ...} or {"group_id": ...}.
# ---------------------------------------------------------------------------


async def _share_target(request: Request) -> tuple[str | None, int | None, JSONResponse | None]:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    email = payload.get("email")
    gid = payload.get("group_id")
    if (email in (None, "")) == (gid in (None, "")):
        return None, None, JSONResponse(
            {"error": "give exactly one of email or group_id"}, status_code=400)
    return (str(email) if email not in (None, "") else None,
            gid if gid not in (None, "") else None, None)


def _share_gate(request: Request, entry_id: str):
    email, refusal = _actor(request)
    if refusal:
        return None, None, refusal
    vault = _vault_module()
    if not vault.is_provisioned():
        return None, None, _not_provisioned()
    entry = _own_entry(vault, entry_id, email)
    if entry is None:
        return None, None, _not_found()
    return email, entry, None


@api.get("/{entry_id}/shares")
async def api_vault_shares(entry_id: str, request: Request):
    email, entry, refusal = _share_gate(request, entry_id)
    if refusal:
        return refusal
    return JSONResponse({"ok": True, **_shares().shares_of(entry_id)})


@api.post("/{entry_id}/share")
async def api_vault_share(entry_id: str, request: Request):
    tap = _tap_only(request, "share")
    if tap:
        return tap
    email, entry, refusal = _share_gate(request, entry_id)
    if refusal:
        return refusal
    if (entry.get("kind") or "") == "passkey":
        # A passkey signs in AS its owner; a session browser only ever
        # installs the requester's OWN. Sharing one would be a
        # promise the use path refuses to keep.
        return JSONResponse({"error": "passkeys_not_shareable"}, status_code=400)
    target, gid, bad = await _share_target(request)
    if bad:
        return bad
    try:
        _shares().share_entry(entry, email=target, group_id=gid, actor=email,
                              actor_is_primary=_is_primary(email))
    except PermissionError:
        return _not_found()
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, **_shares().shares_of(entry_id)})


@api.delete("/{entry_id}/share")
async def api_vault_unshare(entry_id: str, request: Request):
    email, entry, refusal = _share_gate(request, entry_id)
    if refusal:
        return refusal
    if (entry.get("kind") or "") == "passkey":
        # A passkey signs in AS its owner; a session browser only ever
        # installs the requester's OWN. Sharing one would be a
        # promise the use path refuses to keep.
        return JSONResponse({"error": "passkeys_not_shareable"}, status_code=400)
    target, gid, bad = await _share_target(request)
    if bad:
        return bad
    try:
        removed = _shares().unshare_entry(
            entry, email=target, group_id=gid, actor=email,
            actor_is_primary=_is_primary(email))
    except PermissionError:
        return _not_found()
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "removed": removed,
                         **_shares().shares_of(entry_id)})


def register_router(app) -> None:
    app.include_router(router)
    app.include_router(api)
