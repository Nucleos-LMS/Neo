"""One accessor for an app's credentials, driven by its RECORD (slice S2).

Previously, every wrapper resolved its own tokens by name: the Slack
wrapper called ``connections.credentials_for(requester, "slack")``, opened the
file, checked ``slack_enabled.flag``, knew the blob stores ``user_token`` and
``user_scope``, and read the bot token straight from the environment. That is
the provider knowledge this module takes over, so a wrapper asks

    app_credentials.user_token(slug, requester)
    app_credentials.org_token(slug, "bot", env_fallback="<ENV NAME>")

and gets the same answer for ANY app record. Nothing here names a provider.

What the record decides (it is untrusted input, so only DATA, never a path):

  * ``identity_mode`` -- "personal" means the requester's OWN credential or
    nothing, ever (never someone else's, never the org's);
  * ``per_user_only`` -- the legacy flat creds-dir file is read-never;
  * ``oauth.required_field`` / ``oauth.token_fields`` -- which stored key is
    the token (plus its aliases: keys filled from the same response path);
  * ``oauth.scope_separator`` -- how the stored scope string splits;
  * ``org_credentials`` -- which ORG credentials (a bot token, an app-level
    token) the app runs on. Each is a Neo system secret in the vault named
    ``app:<slug>:<cred>`` (``neo.core.app_secrets``), rotated by a
    SECRET_CARD. See :func:`validate_org_credentials`.

What is DERIVED, never read from the record: every file location (the
connections choke point owns those) and every vault label. An environment
variable is only ever consulted when the CALLER (trusted code) names it, so a
record cannot point itself at an arbitrary env var.

Token values are never logged and never put in an exception message.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.app_credentials")

_CRED_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_ORG_CRED_KEYS = {"what", "prefix", "label", "help"}
MAX_ORG_CREDENTIALS = 8


# --- record ------------------------------------------------------------------

def _spec(slug: str) -> dict | None:
    """The record for ``slug``: the stored row, else the SHIPPED seed of the
    same slug (a process that cannot open the record store -- an isolated
    turn user -- must resolve a built-in exactly as the web process does,
    which is what the registry's own seed fallback does too). Read-only:
    a credential lookup never seeds or writes. Unscoped: callers are the
    app's own wrapper, and the per-person rules below do the gating."""
    spec = None
    try:
        from neo.domain import org_apps  # noqa: WPS433
        spec = org_apps.get_spec(slug)
    except Exception:  # noqa: BLE001 — store unreadable: try the seed
        log.debug("app_credentials: record lookup failed slug=%s", slug,
                  exc_info=True)
    if not isinstance(spec, dict):
        try:
            from neo.domain import app_seed  # noqa: WPS433
            spec = (app_seed.seeds().get(slug) or {}).get("spec")
        except Exception:  # noqa: BLE001
            spec = None
    return spec if isinstance(spec, dict) else None


def _oauth(spec: dict | None) -> dict:
    block = (spec or {}).get("oauth")
    return block if isinstance(block, dict) else {}


def _aliases(spec: dict | None, key: str) -> list[str]:
    """Every stored key the record fills from the SAME response path as
    ``key``, then ``key`` itself. (A record may store one value under two
    names -- a generic key and a provider-specific alias; either one present
    is the credential.) The ALIAS is tried first: it is the specific name a
    pre-record writer used, so a legacy blob whose generic key holds
    something else still resolves exactly as the hand-written wrapper did."""
    tf = _oauth(spec).get("token_fields")
    out: list[str] = []
    if isinstance(tf, dict) and key in tf:
        out += [k for k, p in tf.items() if k != key and p == tf[key]]
    return out + [key]


def _first(data: dict, keys: list[str]) -> Any:
    for k in keys:
        v = data.get(k)
        if v:
            return v
    return None


# --- the person's own credential --------------------------------------------

def _connections():
    from neo.core import connections  # noqa: WPS433
    return connections


def _identity_mode(spec: dict | None) -> str:
    mode = str((spec or {}).get("identity_mode") or "").strip().lower()
    return mode if mode in ("personal", "org", "split") else "personal"


def _forbid_flat(slug: str, path: Path | None) -> Path | None:
    """Read-never belt for a per_user_only app: the legacy shared flat file
    is refused even if resolution ever hands it back. Fails CLOSED."""
    if path is None:
        return None
    try:
        from neo.core import paths as _paths  # noqa: WPS433
        fname = _connections()._legacy_filename(slug) or f"{slug}.json"
        if path.resolve() == (_paths.creds_dir() / fname).resolve():
            return None
    except Exception:  # noqa: BLE001 — cannot prove it isn't the flat file
        return None
    return path


def _who(requester: str | None) -> str | None:
    """The person a lookup is FOR. An explicit requester wins. With none named,
    a spawned turn's own declared requester (NEO_REQUESTER, set by the engine
    for that turn and nobody else) is the person, exactly as
    ``connections.resolve_token_file`` reads it for ClickUp and friends: the
    model's bash snippets call ``search_messages(q)`` with no argument. Outside
    a turn there is no declared person and the answer stays None (refused), so
    a timer or script never becomes the owner."""
    if (requester or "").strip():
        return requester
    try:
        return _connections().current_principal()
    except Exception:  # noqa: BLE001
        return None


def user_grant(slug: str, requester: str | None, *, action: str | None = None):
    """The choke point's grant for ``requester`` on ``slug`` (or None)."""
    try:
        return _connections().credentials_for(
            _who(requester), slug, action=action)
    except Exception:  # noqa: BLE001 — resolution failure = no credential
        return None


def user_token_path(slug: str, requester: str | None, *,
                    action: str | None = None,
                    _spec_: dict | None = None) -> Path | None:
    """REQUESTER's usable credential file for ``slug``, or None.

    A "personal" app resolves the requester's OWN file or nothing -- never a
    fallback to another person or the org. None requester = the primary user
    (single-tenant back-compat, as the choke point defines it)."""
    spec = _spec_ if _spec_ is not None else _spec(slug)
    grant = user_grant(slug, requester, action=action)
    if grant is None or grant.token_path is None:
        return None
    if _identity_mode(spec) == "personal" and grant.source != "own":
        return None
    if getattr(grant, "requires_approval", False):
        return None
    path = grant.token_path
    if spec is None or spec.get("per_user_only"):
        # Unknown record = unknown sharing rules: keep the belt on.
        path = _forbid_flat(slug, path)
    return path


def user_token_data(slug: str, requester: str | None, *,
                    action: str | None = None,
                    require_flag: bool = True,
                    _spec_: dict | None = None) -> dict | None:
    """The stored credential blob, or None. Honours the app's enable flag
    (a paused connection is no credential) unless ``require_flag`` is off.
    Never raises."""
    tp = user_token_path(slug, requester, action=action, _spec_=_spec_)
    if tp is None:
        return None
    try:
        if require_flag:
            flag = _connections().flag_path(_who(requester), slug)
            if flag is not None and not flag.exists():
                return None
        data = json.loads(tp.read_text())
    except Exception:  # noqa: BLE001 — unreadable / flag hiccup: fail closed
        return None
    if not isinstance(data, dict):
        return None
    # An opted-in oauth record's short-lived token is refreshed here, at the
    # one read every wrapper shares (None = the grant was refused: reconnect).
    from neo.domain import app_auth  # noqa: WPS433
    spec = _spec_ if _spec_ is not None else _spec(slug)
    return app_auth.fresh_blob(slug, tp, data=data, spec=spec)


def user_token(slug: str, requester: str | None, *,
               action: str | None = None,
               env_override: str | None = None) -> str | None:
    """REQUESTER's own token for ``slug``, or None.

    ``env_override`` is an env var NAME the calling wrapper trusts as a
    test/manual override (it wins when set). It comes from code, never from
    the record."""
    if env_override:
        env = os.environ.get(env_override)
        if env:
            return env
    spec = _spec(slug)
    data = user_token_data(slug, requester, action=action, _spec_=spec)
    if data is None:
        return None
    req = _oauth(spec).get("required_field") or "access_token"
    tok = _first(data, _aliases(spec, req))
    return tok if isinstance(tok, str) and tok else None


def user_scopes(slug: str, requester: str | None, *,
                action: str | None = None) -> set[str]:
    """Scopes recorded on REQUESTER's stored grant (empty = unknown).

    Read from the stored ``scope`` key (or any alias the record fills from
    the same response path), split on the record's ``scope_separator``.
    Does not consult the enable flag -- callers pair it with user_token."""
    spec = _spec(slug)
    data = user_token_data(slug, requester, action=action, require_flag=False,
                           _spec_=spec)
    if not data:
        return set()
    raw = _first(data, _aliases(spec, "scope")) or ""
    if not isinstance(raw, str):
        return set()
    sep = _oauth(spec).get("scope_separator") or " "
    return {s.strip() for s in raw.split(sep) if s.strip()}


def deny_reason(slug: str, requester: str | None, *,
                action: str | None = None) -> str | None:
    """Why the choke point refused REQUESTER (an unreadable vault, a hidden
    app) -- as opposed to a plain "never connected" (None)."""
    grant = user_grant(slug, requester, action=action)
    return getattr(grant, "deny_reason", None) if grant is not None else None


# --- the org's own credentials (bot tokens, app-level tokens) ----------------

def validate_org_credentials(block: Any) -> list[str]:
    """Reasons an ``org_credentials`` field can't be stored ([] = fine).

        {"bot": {"what": "Bot token (…) the app posts with", "prefix": "xoxb-"}}

    Keys name the credential (``[a-z][a-z0-9_]*``); the vault entry and its
    label are derived from (slug, key). ``prefix``, when set, is the shape a
    stored value must have to be used at all."""
    if not isinstance(block, dict):
        return ["org_credentials must be an object"]
    errs: list[str] = []
    if not block or len(block) > MAX_ORG_CREDENTIALS:
        errs.append(f"org_credentials must declare 1-{MAX_ORG_CREDENTIALS} "
                    "credentials")
    for name, decl in block.items():
        if not isinstance(name, str) or not _CRED_RE.match(name):
            errs.append(f"org_credentials: bad name {name!r}")
            continue
        if not isinstance(decl, dict):
            errs.append(f"org_credentials.{name} must be an object")
            continue
        bad = set(decl) - _ORG_CRED_KEYS
        if bad:
            errs.append(f"org_credentials.{name}: unknown keys {sorted(bad)}")
        what = decl.get("what")
        if what is not None and (not isinstance(what, str) or len(what) > 200):
            errs.append(f"org_credentials.{name}.what must be text of at most "
                        "200 chars")
        for k, cap in (("label", 60), ("help", 300)):   # the setup form's words
            v = decl.get(k)
            if v is not None and (not isinstance(v, str) or not v or len(v) > cap):
                errs.append(f"org_credentials.{name}.{k} must be text of 1-{cap} "
                            "chars")
        pre = decl.get("prefix")
        if pre is not None and not (isinstance(pre, str)
                                    and _PREFIX_RE.match(pre)):
            errs.append(f"org_credentials.{name}.prefix must be 1-16 chars of "
                        "[A-Za-z0-9_-]")
    return errs


def declared_org_credential(slug: str, cred: str,
                            spec: dict | None = None) -> dict | None:
    """The record's declaration of org credential ``cred``, or None."""
    spec = spec if spec is not None else _spec(slug)
    block = (spec or {}).get("org_credentials")
    if not isinstance(block, dict) or validate_org_credentials(block):
        return None
    decl = block.get(cred)
    return decl if isinstance(decl, dict) else None


def org_secret_name(slug: str, cred: str) -> str:
    """The vault system-secret name for (slug, cred) -- see app_secrets."""
    from neo.core import app_secrets  # noqa: WPS433
    return app_secrets.app_secret_name(slug, cred)


# A credential is one opaque token: printable ASCII, no whitespace, no control
# characters. A CR/LF inside a "token" is header injection waiting for an HTTP
# client ("xoxb-abc\r\nX-Injected: 1" passed a bare
# startswith check), so the WHOLE value is checked, on every source.
_TOKEN_CHARSET_RE = re.compile(r"[\x21-\x7e]{1,4096}")


def _token_charset_ok(val: str) -> bool:
    return bool(_TOKEN_CHARSET_RE.fullmatch(val or ""))


def _shipped_prefix(slug: str, cred: str) -> str | None:
    """The SHIPPED record's declared prefix for (slug, cred), or None. A
    stored record may add shape but never remove it: this is the floor."""
    try:
        from neo.domain import app_seed  # noqa: WPS433
        spec = (app_seed.seeds().get(slug) or {}).get("spec") or {}
        decl = declared_org_credential(slug, cred, spec=spec) if spec else None
        pre = (decl or {}).get("prefix")
        return pre if isinstance(pre, str) and pre else None
    except Exception:  # noqa: BLE001 — no seed: the stored record decides
        return None


def _org_value_ok(slug: str, cred: str, decl: dict, val: str) -> bool:
    """Does vault value ``val`` have the shape (slug, cred) demands? The
    stored declaration's prefix AND the shipped one's both apply."""
    if not _token_charset_ok(val):
        return False
    for pre in (decl.get("prefix"), _shipped_prefix(slug, cred)):
        if pre and not val.startswith(pre):
            return False
    return True


def org_token(slug: str, cred: str, *, env_fallback: str | None = None,
              legacy_secret: str | None = None) -> str:
    """The org credential ``cred`` for ``slug``, or ''.

    Order: the vault system secret ``app:<slug>:<cred>`` -- honoured only
    when the record DECLARES ``cred`` and the value has the declared shape
    -- then ``legacy_secret``, a pre-existing vault system-secret NAME the
    calling wrapper trusts (returned stripped; its caller owns the PREFIX rule
    it always applied, but like every source it must be one token: no
    whitespace or control characters), then ``env_fallback``, an env var NAME the
    calling wrapper trusts (the pre-vault home of the token; kept so
    nothing breaks). Both names come from trusted calling code, never from
    the record. Never raises."""
    try:
        decl = declared_org_credential(slug, cred)
        if decl is not None:
            from neo.core import app_secrets  # noqa: WPS433
            val = (app_secrets.get(org_secret_name(slug, cred)) or "").strip()
            if val and not _org_value_ok(slug, cred, decl, val):
                log.warning("app_credentials: vault %s:%s has the wrong shape "
                            "-- ignoring it", slug, cred)
                val = ""
            if val:
                return val
    except Exception:  # noqa: BLE001 — vault unreadable: use the fallback
        log.debug("app_credentials: vault read failed %s:%s", slug, cred,
                  exc_info=True)
    if legacy_secret:
        try:
            from neo.core import app_secrets  # noqa: WPS433
            val = (app_secrets.get(legacy_secret) or "").strip()
            if val and not _token_charset_ok(val):
                log.warning("app_credentials: legacy secret %s is not a single "
                            "token -- ignoring it", legacy_secret)
                val = ""
            if val:
                return val
        except Exception:  # noqa: BLE001 — vault unreadable: use the env
            log.debug("app_credentials: legacy secret read failed %s",
                      legacy_secret, exc_info=True)
    if env_fallback:
        val = (os.environ.get(env_fallback) or "").strip()
        if val and not _token_charset_ok(val):
            log.warning("app_credentials: env %s is not a single token -- "
                        "ignoring it", env_fallback)
            return ""
        return val
    return ""


_FLAG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


def org_flag_on(slug: str, *, creds_dir: Path | None = None) -> bool:
    """Is ``slug``'s ORG-level enable flag set? (The flat flag beside the org
    credentials -- what "this app is set up for the org" has always meant
    to a surface that uses the org's own client, e.g. a directory lookup.)

    The flag's NAME comes from the SHIPPED record only (``flag_file``), never
    a stored/editable row, and must be a bare file name. No shipped record,
    no flag declared, a bad name or any error -> False."""
    try:
        from neo.domain import app_seed  # noqa: WPS433
        spec = (app_seed.seeds().get(slug) or {}).get("spec") or {}
        name = spec.get("flag_file")
        # a bare name: the pattern admits no "/" so it cannot leave creds_dir
        if not (isinstance(name, str) and _FLAG_NAME_RE.fullmatch(name)):
            return False
        if creds_dir is None:
            from neo.core.paths import creds_dir as _cd  # noqa: WPS433
            creds_dir = Path(_cd())
        return (Path(creds_dir) / name).exists()
    except Exception:  # noqa: BLE001
        return False
