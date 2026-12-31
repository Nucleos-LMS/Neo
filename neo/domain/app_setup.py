"""Record-driven setup wizard pieces for oauth apps (slice S2).

The new-org wizard (``neo/web/routes/setup.py``) used to know one provider by
name: a ``_validate_slack`` with Slack's id/secret shapes, its authorize host
and its ``auth.test`` ping, and a ``slack_manifest()`` in the registry with
Slack's scopes and events. Both are DATA about one app, so they now live with
that app's record and this module is the one engine behind them. Nothing here
names a provider.

The record's ``oauth.setup`` block may carry, beside S1's
``console_url``/``steps``/``manifest``::

    "field_checks": {                  # shape checks on the pasted fields
      "client_id":     {"pattern": "^…$", "message": "…"},
      "client_secret": {"pattern": "^…$", "lowercase": true, "message": "…"}
    },
    "strict_redirect": true,           # redirect_uri must end /auth/<slug>/callback
    "live_check": {                    # optional no-side-effect ping
      "name": "auth.test", "field": "bot_token",
      "url": "https://provider.example/api/auth.test",
      "ok_field": "ok", "error_field": "error",
      "summary": "OK — installed in '{team}' as {user}."
    }

``field_checks`` (a regex is code), ``strict_redirect`` and ``live_check``
(it POSTs a pasted secret) are read ONLY from the SHIPPED record file
(``neo/domain/app_records/<slug>.json`` -- code reviewed in this repo), never
from the stored row: an edited row, even a system-owned one, cannot inject a
regex or point the ping elsewhere. A slug with no shipped checks gets the
generic oauth client validator, exactly as before. ``live_check.url`` must
also share the registrable domain of the shipped ``token_url``.

The manifest template is DERIVED from the slug —
``neo/domain/app_records/manifests/<slug>.json`` — never a record path, and
exists only for shipped apps. Template strings may contain ``{origin}`` and
``{callback_url}``; a node ``{"$org_name": "Bot ({org_name})", "$default":
"Bot", "$max": 80}`` becomes the org-named value when an org name is given.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from neo.core import net_reach

MANIFEST_DIR = Path(__file__).resolve().parent / "app_records" / "manifests"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_TPL_KEY_RE = re.compile(r"\{([a-z_][a-z0-9_]{0,40})\}")
FIELD_CHECK_KEYS = {"pattern", "lowercase", "message"}
LIVE_CHECK_KEYS = {"name", "field", "url", "ok_field", "error_field", "summary"}
MAX_FIELD_LEN = 512
#: the pasted fields a check may look at (the client-file keys)
CHECKABLE_FIELDS = ("client_id", "client_secret", "redirect_uri")


# --- schema (called from app_auth.validate_oauth) ---------------------------

def validate_setup_extras(setup: dict, oauth: dict) -> list[str]:
    errs: list[str] = []
    fc = setup.get("field_checks")
    if fc is not None:
        if not isinstance(fc, dict) or len(fc) > 8:
            errs.append("oauth.setup.field_checks must map at most 8 fields "
                        "to checks")
        else:
            for name, chk in fc.items():
                if name not in CHECKABLE_FIELDS or not isinstance(chk, dict):
                    errs.append(f"oauth.setup.field_checks: bad entry {name!r}")
                    continue
                bad = set(chk) - FIELD_CHECK_KEYS
                if bad:
                    errs.append(f"oauth.setup.field_checks.{name}: unknown "
                                f"keys {sorted(bad)}")
                pat = chk.get("pattern")
                try:
                    ok = isinstance(pat, str) and len(pat) <= 200 and \
                        re.compile(pat) is not None
                except re.error:
                    ok = False
                if not ok:
                    errs.append(f"oauth.setup.field_checks.{name}.pattern "
                                "must be a regex of at most 200 chars")
                msg = chk.get("message")
                if msg is not None and (not isinstance(msg, str)
                                        or len(msg) > 300):
                    errs.append(f"oauth.setup.field_checks.{name}.message "
                                "must be text of at most 300 chars")
                if chk.get("lowercase") is not None and \
                        not isinstance(chk["lowercase"], bool):
                    errs.append(f"oauth.setup.field_checks.{name}.lowercase "
                                "must be true or false")
    sr = setup.get("strict_redirect")
    if sr is not None and not isinstance(sr, bool):
        errs.append("oauth.setup.strict_redirect must be true or false")
    lc = setup.get("live_check")
    if lc is not None:
        errs += _validate_live_check(lc, oauth)
    return errs


def _validate_live_check(lc: Any, oauth: dict) -> list[str]:
    from neo.domain.org_apps import _url_problem  # noqa: WPS433

    if not isinstance(lc, dict):
        return ["oauth.setup.live_check must be an object"]
    errs: list[str] = []
    bad = set(lc) - LIVE_CHECK_KEYS
    if bad:
        errs.append(f"oauth.setup.live_check: unknown keys {sorted(bad)}")
    for f in ("name", "field", "url"):
        if not isinstance(lc.get(f), str) or not lc.get(f):
            errs.append(f"oauth.setup.live_check.{f} is required")
    if isinstance(lc.get("field"), str) and not _FIELD_RE.match(lc["field"]):
        errs.append("oauth.setup.live_check.field must be a plain field name")
    if isinstance(lc.get("url"), str) and lc.get("url"):
        p = _url_problem(lc["url"], "oauth.setup.live_check.url")
        if p:
            errs.append(p)
        elif not same_site(lc["url"], (oauth or {}).get("token_url") or ""):
            errs.append("oauth.setup.live_check.url must be on the same site "
                        "as oauth.token_url")
    for f in ("ok_field", "error_field"):
        v = lc.get(f)
        if v is not None and not (isinstance(v, str) and _FIELD_RE.match(v)):
            errs.append(f"oauth.setup.live_check.{f} must be a plain field "
                        "name")
    for f in ("name", "summary"):
        v = lc.get(f)
        if v is not None and (not isinstance(v, str) or len(v) > 300):
            errs.append(f"oauth.setup.live_check.{f} must be text of at most "
                        "300 chars")
    return errs


def same_site(a: str, b: str) -> bool:
    from neo.domain.org_apps import _registrable_domain  # noqa: WPS433
    try:
        da, db = _registrable_domain(a), _registrable_domain(b)
    except Exception:  # noqa: BLE001
        return False
    return bool(da) and da == db


# --- trust -------------------------------------------------------------------

def shipped_oauth(slug: str) -> dict:
    """The ``oauth`` block of ``slug``'s SHIPPED record file ({} if none).
    The trusted source of the checks below -- never the stored row."""
    try:
        from neo.domain import app_seed  # noqa: WPS433
        spec = (app_seed.seeds().get(slug) or {}).get("spec") or {}
    except Exception:  # noqa: BLE001 — no seed: nothing trusted
        return {}
    block = spec.get("oauth") if isinstance(spec, dict) else None
    if not isinstance(block, dict):
        return {}
    setup = block.get("setup")
    if setup is not None and (not isinstance(setup, dict)
                              or validate_setup_extras(setup, block)):
        return {}
    return block


def shipped_setup(slug: str) -> dict:
    setup = shipped_oauth(slug).get("setup")
    return setup if isinstance(setup, dict) else {}


# --- credential validation ----------------------------------------------------

def has_record_validator(slug: str) -> bool:
    """A shipped oauth record declaring field_checks gets the record validator."""
    return bool(shipped_setup(slug).get("field_checks"))


def validate_credentials(slug: str, fields: dict, origin: str,
                         ) -> tuple[dict | None, list[str], list[str]]:
    """(blob_to_write, errors, notes) for a SHIPPED oauth record, driven by
    its ``setup`` block. The blob is exactly the keys app_auth.load_client
    reads: client_id / client_secret / redirect_uri."""
    from neo.domain import app_auth  # noqa: WPS433

    spec = app_auth.oauth_record(slug) or {}
    block = spec.get("oauth") or {}
    trusted = shipped_oauth(slug)
    setup = trusted.get("setup") or {}
    errors: list[str] = []
    notes: list[str] = []
    vals = {k: str(fields.get(k) or "").strip()
            for k in ("client_id", "client_secret")}
    cb = app_auth.callback_path(slug)
    redirect = str(fields.get("redirect_uri") or "").strip() or f"{origin}{cb}"
    for name, chk in (setup.get("field_checks") or {}).items():
        val = str(fields.get(name) or "").strip()[:MAX_FIELD_LEN]
        if chk.get("lowercase"):
            val = val.lower()
        if not re.match(chk["pattern"], val):
            errors.append(chk.get("message") or f"{name} doesn't look right.")
    if setup.get("strict_redirect"):
        if not redirect.startswith("https://") or not redirect.endswith(cb):
            where = ("the manifest's redirect URL" if setup.get("manifest")
                     else "the provider app's redirect URL")
            errors.append(
                f"redirect_uri must be https and end with {cb} "
                f"(and must match {where} exactly).")
    elif not redirect.startswith("https://"):
        errors.append("redirect_uri must be https.")
    if errors:
        return None, errors, notes
    # The authorize URL the connect flow builds, with a one-scope probe.
    first = list(block.get("scopes") or ())[:1]
    url = app_auth.authorize_url(
        slug, block, {"client_id": vals["client_id"], "redirect_uri": redirect,
                      "scopes": first}, "wizard-validate", origin)
    base, _, params = url.partition("?")
    notes.append(f"Authorize URL builds cleanly: {base}?{params[:60]}…")
    lc = setup.get("live_check")
    if isinstance(lc, dict):
        _live_check(lc, trusted, fields, errors, notes)
    blob = {
        "client_id": vals["client_id"],
        "client_secret": vals["client_secret"],
        "redirect_uri": redirect,
    }
    return (None if errors else blob), errors, notes


def _live_check(lc: dict, block: dict, fields: dict, errors: list[str],
                notes: list[str]) -> None:
    secret = str(fields.get(lc.get("field") or "") or "").strip()
    if not secret:
        return
    name = lc.get("name") or "live check"
    url = lc.get("url") or ""
    if not same_site(url, block.get("token_url") or ""):
        notes.append(f"{name} skipped (its URL is not the provider's site).")
        return
    try:
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {secret}"},
            data=b"", method="POST")
        from neo.core import public_http  # noqa: WPS433
        with public_http.open_same_host(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode())
        okf = lc.get("ok_field") or "ok"
        if isinstance(payload, dict) and payload.get(okf):
            tpl = lc.get("summary") or f"{name} OK."
            notes.append(_TPL_KEY_RE.sub(
                lambda m: str(payload.get(m.group(1))), tpl))
        else:
            err = (payload or {}).get(lc.get("error_field") or "error") \
                if isinstance(payload, dict) else None
            errors.append(f"{name} failed: {err}")
    except Exception as e:  # noqa: BLE001 — network failure ≠ bad creds
        notes.append(f"{name} unreachable ({e}) — saved without live check.")


# --- manifest ------------------------------------------------------------------

def manifest_path(slug: str) -> Path | None:
    if not _SLUG_RE.match(slug or ""):
        return None
    p = MANIFEST_DIR / f"{slug}.json"
    return p if p.is_file() else None


def has_manifest(slug: str) -> bool:
    return manifest_path(slug) is not None


def _assistant_name() -> str:
    """The instance's configured assistant name (default Neo): what a new
    app is called in the provider console, never a product-specific bot name."""
    try:
        from neo.domain import org_people  # noqa: WPS433
        return org_people.assistant_name() or "Neo"
    except Exception:  # noqa: BLE001
        return "Neo"


def _render(node: Any, subs: dict[str, str], org_name: str | None) -> Any:
    if isinstance(node, dict):
        if "$org_name" in node:
            if org_name:
                val = (str(node["$org_name"]).replace("{org_name}", org_name)
                       .replace("{assistant_name}", _assistant_name()))
                mx = node.get("$max")
                return val[:mx] if isinstance(mx, int) else val
            d = node.get("$default")
            return d.replace("{assistant_name}", _assistant_name()) if isinstance(d, str) else d
        return {k: _render(v, subs, org_name) for k, v in node.items()}
    if isinstance(node, list):
        return [_render(v, subs, org_name) for v in node]
    if isinstance(node, str):
        # one pass: an inserted value is never re-expanded
        return _TPL_KEY_RE.sub(lambda m: subs.get(m.group(1), m.group(0)), node)
    return node


def render_manifest(slug: str, origin: str, *, org_name: str | None = None,
                    fmt: str = "yaml") -> str:
    """The provider app manifest for a NEW org, from the shipped template,
    with this org's origin templated into the OAuth redirect. ``fmt`` is
    "yaml" or "json". Raises LookupError when there is no template and
    ValueError on a bad origin."""
    from neo.core.integrations_registry import _yaml_dump  # noqa: WPS433
    from neo.domain import app_auth  # noqa: WPS433

    path = manifest_path(slug)
    if path is None:
        raise LookupError(f"no manifest template for {slug}")
    origin = (origin or "").strip().rstrip("/")
    if not origin.startswith("http"):
        raise ValueError(f"origin must be an https URL, got {origin!r}")
    tpl = json.loads(path.read_text())
    manifest = _render(tpl, {
        "callback_url": f"{origin}{app_auth.callback_path(slug)}",
        "origin": origin,
    }, org_name or None)
    if fmt == "json":
        return json.dumps(manifest, indent=2)
    return _yaml_dump(manifest) + "\n"


def manifest_values(slug: str, *path: str) -> list:
    """A list inside the RAW template (e.g. the user scopes), for checks."""
    p = manifest_path(slug)
    if p is None:
        return []
    node: Any = json.loads(p.read_text())
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    return list(node) if isinstance(node, list) else []


def main(argv: list[str] | None = None) -> int:
    """Print an app's manifest for a human to paste into the provider console
    -- the SAME render the setup wizard serves, from the one template:

        python3 -m neo.domain.app_setup manifest slack --origin https://neo.example.org
        python3 -m neo.domain.app_setup manifest slack --origin … --org "Acme" --json
    """
    import argparse

    ap = argparse.ArgumentParser(prog="python3 -m neo.domain.app_setup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest", help="render an app manifest template")
    m.add_argument("slug")
    m.add_argument("--origin", required=True,
                   help="this deployment's public https origin")
    m.add_argument("--org", default=None, help="org name for the bot's name")
    m.add_argument("--json", action="store_true", help="JSON instead of YAML")
    args = ap.parse_args(argv)
    try:
        out = render_manifest(args.slug, args.origin, org_name=args.org,
                              fmt="json" if args.json else "yaml")
    except (LookupError, ValueError) as e:
        print(f"error: {e}", file=__import__("sys").stderr)
        return 2
    print(out, end="" if out.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
