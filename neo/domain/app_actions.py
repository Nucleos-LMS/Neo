"""App ACTIONS: an app's UI asks Neo to change something, AS THE VIEWER.

Anyone can VIEW an admin app, but to MAKE CHANGES from
it you must have your OWN admin account connected in Neo; if you don't, the
app asks you to connect one. The change then runs with that viewer's
connection and is attributed to them. Phase 2: client orgs opt in to let
the operator change settings in OUs THEY choose — so nothing here names an
org, an OU or a device: the ceilings are this deployment's DATA (below).

THE CONTRACT (what an app sees)
-------------------------------
The record declares named actions in ``app_actions``::

    {"set_policy": {"label": "Set a Chrome policy on an OU",
                    "connection": "tenant_gadmin",
                    "executor": "google_admin", "op": "policies.set"},
     "scan":       {"label": "Scan with my session",
                    "connection": "some_browser_app", "entry": "scan"}}

and the app's own JS calls, under its token prefix (no cookie, no session)::

    GET  _echo/act                 -> the actions + whether YOU are connected
    POST _echo/act/<name>          {"params": {...}, "dry_run": true}
    GET  _echo/act/_log            -> recent audit rows (yours; all for managers)

A POST answers one of:

* ``409 {"needs_connect": {"slug", "display_name", "connect_url"}}`` — the
  viewer has no usable credential of THEIR OWN for that connection. The UI
  shows a "Connect your … account" button that opens ``connect_url`` in a
  TOP-LEVEL window (it is Neo's own origin; it cannot run in the app frame).
* ``403 {"error": "out_of_scope", ...}`` — the guard refused a target.
* ``200 {"ok": true, "dry_run": ..., "result": ..., "audit_id": N}``.

Every POST — refused, dry run or applied — is a row in ``app_action_log``.

TWO WAYS AN ACTION RUNS, and why the guard decides which
--------------------------------------------------------
``entry``: a function in the app's stored script, run by app_runner in the
systemd sandbox with the VIEWER's credential for ``connection``. Generic, but
the script holds the raw credential, so nothing server-side can stop it from
calling whatever that credential reaches. That is fine for a connection with
no scope policy; it is NOT fine for one that has a ceiling, so a
script action on a scoped connection is refused outright.

``executor``: a platform operation (``google_admin``: org units, ChromeOS
device moves, Chrome Policy batchModify/batchInherit). Neo itself makes the
API call with the viewer's credential, and builds every request from targets
the guard approved — the app never hands Neo an id or a URL to call. This is
the only way a scoped connection can be written to.

THE SCOPE (per connection, owned by a super admin)
--------------------------------------------------
``app_action_scopes`` holds, per connection slug, the targets a write may
touch: ``ou_roots`` (an OU and its children), ``device_serials`` and their
``device_origins`` (a device may also go BACK to where it came from). No row
means no writes at all. A CEILING bounds what any row may grant. It applies by
connection slug AND by the credential's own account domain, so connecting the
same tenant under a new slug does not escape it. A super admin's request is
checked exactly like anyone's.

CEILINGS ARE DEPLOYMENT DATA, not code: OU names, device serials and a tenant
domain belong to one org and must not ship inside a release. They live in
``app_action_ceilings``, one row per connection slug or account domain, and only ever TIGHTEN from the API side:

* ``ceiling_set`` adds a ceiling or narrows one (super admin).
* Widening or removing one needs ``widen=True``, which only the operator CLI
  passes (``ceiling-set --widen`` / ``ceiling-clear``): no HTTP route can
  loosen a ceiling, and every change is an audit row.
* FAIL CLOSED: if the ceilings table cannot be read, every connection is
  treated as ceilinged to nothing (no writes), never as unbounded.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

log = logging.getLogger("app_actions")

# --- ceilings (deployment data, see the module docstring) -------------------


class CeilingsUnreadable(RuntimeError):
    """The ceilings table could not be read; callers must refuse writes."""


SCOPES_DDL = ("CREATE TABLE IF NOT EXISTS app_action_scopes ("
              " connection TEXT PRIMARY KEY, scope TEXT NOT NULL,"
              " set_by TEXT NOT NULL, set_at INTEGER NOT NULL, note TEXT)")
_NOTHING: dict[str, Any] = {"ou_roots": [], "device_serials": [], "device_origins": {}}


def _ceil_conn() -> sqlite3.Connection:
    conn = _conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_action_ceilings ("
        " kind TEXT NOT NULL, key TEXT NOT NULL, ceiling TEXT NOT NULL,"
        " set_by TEXT NOT NULL, set_at INTEGER NOT NULL, note TEXT,"
        " PRIMARY KEY (kind, key))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_action_ceiling_log ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
        " kind TEXT NOT NULL, key TEXT NOT NULL, before TEXT, after TEXT,"
        " actor TEXT NOT NULL, note TEXT)")
    return conn


def _ceiling_key(kind: str, key: str) -> str:
    key = (key or "").strip().lower()
    if kind == "connection":
        if not _SLUG_RE.match(key):
            raise ValueError("bad connection slug")
    elif kind == "domain":
        if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", key):
            raise ValueError("bad account domain")
    else:
        raise ValueError("kind must be 'connection' or 'domain'")
    return key


def ceilings() -> dict[str, dict[str, dict]]:
    """{"connection": {slug: ceiling}, "domain": {domain: ceiling}}.
    Raises CeilingsUnreadable rather than answering "none"."""
    out: dict[str, dict[str, dict]] = {"connection": {}, "domain": {}}
    try:
        rows = _ceil_conn().execute(
            "SELECT kind, key, ceiling FROM app_action_ceilings").fetchall()
    except sqlite3.Error as e:
        raise CeilingsUnreadable(str(e)) from e
    for kind, key, raw in rows:
        try:
            c = _clean_scope(json.loads(raw))
        except (ValueError, TypeError):
            c = dict(_NOTHING)          # a corrupt ceiling allows nothing
        out.setdefault(kind, {})[key] = c
    return out


def ceiling_for(connection: str) -> dict | None:
    return ceilings()["connection"].get((connection or "").lower())


def ceiling_set(kind: str, key: str, ceiling: dict, *, actor: str, note: str = "",
                widen: bool = False) -> dict:
    """Add a ceiling, or narrow one. Widening needs widen=True (operator CLI only)."""
    from neo.domain import org_apps
    actor = (actor or "").strip().lower()
    if not org_apps._is_super(actor):
        raise PermissionError("only a super admin sets a ceiling")
    key = _ceiling_key(kind, key)
    clean = _clean_scope(ceiling)
    with _ceil_conn() as c:
        row = c.execute("SELECT ceiling FROM app_action_ceilings WHERE kind=? AND key=?",
                        (kind, key)).fetchone()
        if row and not widen:
            try:
                errs = within_ceiling(clean, _clean_scope(json.loads(row[0])))
            except (ValueError, TypeError):
                errs = []               # replacing a corrupt row can only help
            if errs:
                raise ValueError("refused — that would WIDEN the ceiling (operator CLI "
                                 "with --widen only): " + "; ".join(errs))
        c.execute("INSERT OR REPLACE INTO app_action_ceilings VALUES (?,?,?,?,?,?)",
                  (kind, key, json.dumps(clean), actor, int(time.time()), note[:300]))
        c.execute("INSERT INTO app_action_ceiling_log (ts, kind, key, before, after, actor, note)"
                  " VALUES (?,?,?,?,?,?,?)",
                  (int(time.time()), kind, key, row[0] if row else None, json.dumps(clean),
                   actor, note[:300]))
    return clean


def ceiling_clear(kind: str, key: str, *, actor: str, widen: bool = False) -> bool:
    """Remove a ceiling — the widest loosening there is, so widen=True only."""
    from neo.domain import org_apps
    actor = (actor or "").strip().lower()
    if not org_apps._is_super(actor):
        raise PermissionError("only a super admin clears a ceiling")
    if not widen:
        raise ValueError("refused — removing a ceiling loosens it (operator CLI with --widen only)")
    key = _ceiling_key(kind, key)
    with _ceil_conn() as c:
        row = c.execute("SELECT ceiling FROM app_action_ceilings WHERE kind=? AND key=?",
                        (kind, key)).fetchone()
        if not row:
            return False
        c.execute("DELETE FROM app_action_ceilings WHERE kind=? AND key=?", (kind, key))
        c.execute("INSERT INTO app_action_ceiling_log (ts, kind, key, before, after, actor, note)"
                  " VALUES (?,?,?,?,NULL,?,?)",
                  (int(time.time()), kind, key, row[0], actor, "cleared"))
    return True


# --- declarations ------------------------------------------------------------

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
MAX_ACTIONS = 24
MAX_PARAMS_BYTES = 64 * 1024
WHO = ("viewers", "managers")


def executors() -> dict[str, Any]:
    """Executor name -> module. Closed set: a record names one, never a path."""
    from neo.core import app_capabilities  # noqa: WPS433
    return app_capabilities.executors()


def validate_actions(acts) -> list[str]:
    """Reasons an ``app_actions`` value can't be stored ([] = fine)."""
    if not isinstance(acts, dict):
        return ["app_actions must be an object of {name: action}"]
    if len(acts) > MAX_ACTIONS:
        return [f"app_actions: at most {MAX_ACTIONS} actions"]
    errs: list[str] = []
    ex = executors()
    allowed = {"label", "description", "connection", "executor", "op", "entry",
               "who", "timeout_s", "on"}
    from neo.domain import voice_hooks  # noqa: WPS433
    for name, a in acts.items():
        where = f"app_actions.{name}"
        if not isinstance(name, str) or not _NAME_RE.match(name):
            errs.append(f"{where}: name must be [a-z][a-z0-9_], 2-41 chars")
            continue
        if not isinstance(a, dict):
            errs.append(f"{where}: must be an object")
            continue
        extra = set(a) - allowed
        if extra:
            errs.append(f"{where}: unknown keys {sorted(extra)}")
        conn = a.get("connection")
        if not isinstance(conn, str) or not _SLUG_RE.match(conn):
            errs.append(f"{where}: 'connection' (the account slug the viewer must "
                        "have connected) is required")
        has_ex, has_entry = a.get("executor") is not None, a.get("entry") is not None
        if has_ex == has_entry:
            errs.append(f"{where}: exactly one of 'executor' or 'entry'")
        if has_ex:
            mod = ex.get(a.get("executor"))
            if mod is None:
                errs.append(f"{where}: unknown executor {a.get('executor')!r} — one "
                            f"of {sorted(ex)}")
            elif a.get("op") not in mod.OPS:
                errs.append(f"{where}: unknown op {a.get('op')!r} — one of "
                            f"{sorted(mod.OPS)}")
        elif a.get("op") is not None:
            errs.append(f"{where}: 'op' only applies with an 'executor'")
        if has_entry and not (isinstance(a.get("entry"), str)
                              and _ENTRY_RE.match(a["entry"])):
            errs.append(f"{where}: 'entry' must be a Python function name")
        if a.get("who") is not None and a.get("who") not in WHO:
            errs.append(f"{where}: 'who' must be one of {WHO}")
        t = a.get("timeout_s")
        if t is not None and not (isinstance(t, int) and 5 <= t <= 300):
            errs.append(f"{where}: timeout_s must be an int 5-300")
        for k in ("label", "description"):
            v = a.get(k)
            if v is not None and (not isinstance(v, str) or len(v) > 300):
                errs.append(f"{where}: {k} must be text under 300 chars")
        # ``on``: voice-loop events that run this action (voice_hooks). Only a
        # sandboxed script entry may be event-driven — an executor acts on a
        # tenant's admin console and is never fired by someone talking.
        if a.get("on") is not None:
            errs.extend(voice_hooks.validate_on(a.get("on"), where))
            if has_ex:
                errs.append(f"{where}: 'on' needs a script 'entry', not an executor")
    return errs


def declared(spec: dict | None) -> dict[str, dict]:
    acts = (spec or {}).get("app_actions") or {}
    return acts if isinstance(acts, dict) else {}


def effect_of(action: dict) -> str:
    """'read' | 'write' — what the guard needs to know."""
    if action.get("executor"):
        mod = executors().get(action["executor"])
        return (mod.OPS.get(action.get("op")) or {}).get("effect", "write") if mod else "write"
    return "write"   # a script is assumed to change things


# --- storage: scopes + audit ---------------------------------------------------


def _conn() -> sqlite3.Connection:
    from neo.domain import org_apps
    conn = org_apps._conn()
    conn.execute(SCOPES_DDL)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_action_log ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
        " slug TEXT NOT NULL, action TEXT NOT NULL, viewer TEXT,"
        " connection TEXT, account TEXT, dry_run INTEGER NOT NULL,"
        " params TEXT, status TEXT NOT NULL, result TEXT, error TEXT)")
    return conn


def _norm_ou(path: str) -> str:
    """Canonical OU path, or ValueError. Refuses '.'/'..' rather than resolving
    them: a guard that normalises a traversal has already been talked into it."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("an OU path is required")
    raw = path.strip()
    if any(c in raw for c in ("\\", "\x00", "\n", "\r")):
        raise ValueError(f"bad OU path {path!r}")
    segs = [s for s in raw.split("/") if s != ""]
    if any(s.strip() in (".", "..") for s in segs):
        raise ValueError(f"OU path {path!r} contains a '.' or '..' segment")
    return "/" + "/".join(segs)


def ou_within(path: str, root: str) -> bool:
    """Is ``path`` the OU ``root`` or one of its children? Case-insensitive,
    segment-wise (so /Org/team-b is NOT inside /Org/team)."""
    p, r = _norm_ou(path).lower(), _norm_ou(root).lower()
    if r == "/":
        return True
    return p == r or p.startswith(r + "/")


def _clean_scope(scope: dict) -> dict:
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    extra = set(scope) - {"ou_roots", "device_serials", "device_origins"}
    if extra:
        raise ValueError(f"unknown scope keys {sorted(extra)}")
    roots = [_norm_ou(r) for r in (scope.get("ou_roots") or [])]
    serials = [str(s).strip().upper() for s in (scope.get("device_serials") or [])]
    if any(not re.fullmatch(r"[A-Z0-9-]{3,40}", s) for s in serials):
        raise ValueError("device_serials must be serial numbers")
    origins = {str(k).strip().upper(): _norm_ou(v)
               for k, v in (scope.get("device_origins") or {}).items()}
    if set(origins) - set(serials):
        raise ValueError("device_origins names a serial not in device_serials")
    return {"ou_roots": roots, "device_serials": serials, "device_origins": origins}


def within_ceiling(scope: dict, ceiling: dict) -> list[str]:
    """Reasons ``scope`` exceeds ``ceiling`` ([] = it only narrows)."""
    errs = []
    croots = ceiling.get("ou_roots") or []
    for r in scope.get("ou_roots") or []:
        if not any(ou_within(r, c) for c in croots):
            errs.append(f"OU {r!r} is outside the ceiling {croots}")
    cser = {s.upper() for s in ceiling.get("device_serials") or []}
    for s in scope.get("device_serials") or []:
        if s.upper() not in cser:
            errs.append(f"device {s!r} is outside the ceiling {sorted(cser)}")
    corig = {k.upper(): _norm_ou(v) for k, v in (ceiling.get("device_origins") or {}).items()}
    for s, o in (scope.get("device_origins") or {}).items():
        if corig.get(s.upper(), "").lower() != _norm_ou(o).lower():
            errs.append(f"device {s!r} origin {o!r} differs from the recorded one")
    return errs


def set_scope(connection: str, scope: dict, *, actor: str, note: str = "") -> dict:
    """Store the write scope for a connection. Super admin only, and never
    wider than that connection's ceiling."""
    from neo.domain import org_apps
    if not org_apps._is_super((actor or "").strip().lower()):
        raise PermissionError("only a super admin sets an action scope")
    if not _SLUG_RE.match(connection or ""):
        raise ValueError("bad connection slug")
    clean = _clean_scope(scope)
    try:
        ceiling = ceiling_for(connection)
    except CeilingsUnreadable as e:
        raise ValueError(f"refused — the ceilings table is unreadable ({e})") from e
    if ceiling is not None:
        errs = within_ceiling(clean, ceiling)
        if errs:
            raise ValueError("refused — " + "; ".join(errs))
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO app_action_scopes VALUES (?,?,?,?,?)",
                  (connection, json.dumps(clean), actor.strip().lower(),
                   int(time.time()), note[:300]))
    return clean


def clear_scope(connection: str, *, actor: str) -> bool:
    from neo.domain import org_apps
    if not org_apps._is_super((actor or "").strip().lower()):
        raise PermissionError("only a super admin clears an action scope")
    with _conn() as c:
        return c.execute("DELETE FROM app_action_scopes WHERE connection=?",
                         (connection,)).rowcount > 0


def stored_scope(connection: str) -> dict | None:
    row = _conn().execute("SELECT scope FROM app_action_scopes WHERE connection=?",
                          (connection,)).fetchone()
    if not row:
        return None
    try:
        return _clean_scope(json.loads(row[0]))
    except (ValueError, TypeError):
        return None     # a corrupt row grants nothing


def effective_scope(connection: str, account: str | None = None) -> dict | None:
    """The scope a WRITE through ``connection`` may touch, or None (no writes).

    stored row (or, for a ceilinged connection with no row, the ceiling itself)
    INTERSECTED with every ceiling that applies — by slug and by the
    credential's account domain."""
    try:
        table = ceilings()
    except CeilingsUnreadable:
        log.error("app_action_ceilings unreadable: refusing every scoped write")
        return None
    ceilings_ = []
    if (connection or "").lower() in table["connection"]:
        ceilings_.append(table["connection"][(connection or "").lower()])
    dom = (account or "").rpartition("@")[2].strip().lower()
    if dom and dom in table["domain"]:
        ceilings_.append(table["domain"][dom])
    scope = stored_scope(connection)
    if scope is None:
        if not ceilings_:
            return None
        scope = _clean_scope(ceilings_[0])
    for ceil in ceilings_:
        # Narrow rather than refuse: keep only what the ceiling allows.
        scope = {
            "ou_roots": [r for r in scope["ou_roots"]
                         if any(ou_within(r, c) for c in ceil["ou_roots"])],
            "device_serials": [s for s in scope["device_serials"]
                               if s.upper() in {x.upper() for x in ceil["device_serials"]}],
            "device_origins": {s: o for s, o in scope["device_origins"].items()
                               if _norm_ou(ceil["device_origins"].get(s, "/x")).lower()
                               == o.lower()},
        }
    return scope


def has_ceiling(connection: str) -> bool:
    try:
        if ceiling_for(connection) is not None:
            return True
    except CeilingsUnreadable:
        return True                     # fail closed: treat as scoped
    return stored_scope(connection) is not None


def domain_has_ceiling(domain: str) -> bool:
    try:
        return (domain or "").strip().lower() in ceilings()["domain"]
    except CeilingsUnreadable:
        return True


def audit(slug: str, action: str, *, viewer: str | None, connection: str | None,
          account: str | None, dry_run: bool, params: Any, status: str,
          result: Any = None, error: str | None = None) -> int:
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO app_action_log (ts, slug, action, viewer, connection, account,"
            " dry_run, params, status, result, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), slug, action, viewer, connection, account,
             1 if dry_run else 0, json.dumps(params, default=str)[:20000], status,
             json.dumps(result, default=str)[:20000] if result is not None else None,
             (error or None) and str(error)[:4000]))
        return int(cur.lastrowid)


def audit_rows(slug: str, *, viewer: str | None = None, limit: int = 50) -> list[dict]:
    q = ("SELECT id, ts, action, viewer, connection, account, dry_run, params, status,"
         " result, error FROM app_action_log WHERE slug=?")
    args: list = [slug]
    if viewer is not None:
        q += " AND viewer=?"
        args.append(viewer)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    out = []
    for r in _conn().execute(q, args).fetchall():
        d = dict(zip(("id", "ts", "action", "viewer", "connection", "account",
                      "dry_run", "params", "status", "result", "error"), r))
        for k in ("params", "result"):
            try:
                d[k] = json.loads(d[k]) if d[k] else None
            except ValueError:
                pass
        d["dry_run"] = bool(d["dry_run"])
        out.append(d)
    return out


# --- credentials ---------------------------------------------------------------


def connect_url(connection: str) -> str:
    """Where a viewer connects their own account: Neo's connection page for
    that slug (the same page a CONNECT_CARD lands on). Absolute, because it
    is opened from the app's own origin."""
    try:
        from neo.core import org_config
        base = org_config.public_base_url().rstrip("/")
    except Exception:  # noqa: BLE001
        base = ""
    return f"{base}/app/integrations?app={quote(connection)}"


def needs_connect(connection: str, reason: str | None = None) -> dict:
    try:
        from neo.domain import org_apps
        spec = org_apps.get_spec(connection) or {}
    except Exception:  # noqa: BLE001
        spec = {}
    return {"slug": connection,
            "display_name": spec.get("display_name") or connection,
            "connect_url": connect_url(connection),
            "reason": reason or "connect your own account to make changes"}


def viewer_grant(viewer: str, connection: str, *, slug: str, action: str):
    """The VIEWER's OWN credential for ``connection`` or None.

    Only source == "own" counts: an org-shared token or a borrowed one would
    make the change in someone else's name, which is the thing this feature
    exists to stop. (Returns the CredentialGrant.)"""
    try:
        from neo.core import connections
        g = connections.credentials_for(viewer, connection,
                                        action=f"app_action:{slug}.{action}")
    except Exception as e:  # noqa: BLE001
        log.info("app_actions: credential lookup failed %s/%s: %s", viewer, connection, e)
        return None
    if not getattr(g, "available", False) or getattr(g, "source", None) != "own":
        return None
    tp = getattr(g, "token_path", None)
    if not tp or not Path(tp).exists():
        return None
    return g


def account_hint(path: Path) -> str:
    """Best-effort account email a credential file names (lowercased, or "").

    Used so a ceilinged tenant connected under an unfamiliar slug is still
    recognised by its domain. Reads field names only; never returns a secret."""
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(d, dict):
        return ""
    for k in ("subject", "admin_email", "delegated_user", "account", "email"):
        v = d.get(k)
        if isinstance(v, str) and "@" in v:
            return v.strip().lower()
    return ""


def is_connected(viewer: str, connection: str) -> bool:
    """Side-effect-free readiness probe for the action list (no usage log)."""
    try:
        from neo.core import connections
        if not (viewer or "").strip() and not connections.failopen_enabled():
            return False    # nobody is not the primary: no "connected" for a blank viewer
        tp = connections.token_path(viewer, connection)
        return bool(tp and Path(tp).exists())
    except Exception:  # noqa: BLE001
        return False


# --- dispatch --------------------------------------------------------------------


class Outcome(dict):
    """A JSON body plus the HTTP status the route should answer with."""

    def __init__(self, status: int, **body):
        super().__init__(**body)
        self.status = status


def list_for(slug: str, spec: dict, viewer: str, *, can_manage: bool) -> list[dict]:
    out = []
    for name, a in declared(spec).items():
        conn = a["connection"]
        allowed = (a.get("who") or "viewers") == "viewers" or can_manage
        ok = is_connected(viewer, conn)
        out.append({"name": name, "label": a.get("label") or name,
                    "description": a.get("description") or "",
                    "effect": effect_of(a), "connection": conn,
                    "allowed": allowed, "connected": ok,
                    **({} if ok else {"needs_connect": needs_connect(conn)})})
    return out


def perform(slug: str, spec: dict, name: str, *, viewer: str, can_manage: bool,
            params: dict | None, dry_run: bool, runner=None) -> Outcome:
    """Run one declared action as ``viewer``. Never raises for a refusal."""
    params = params if isinstance(params, dict) else {}
    act = declared(spec).get(name)
    if act is None:
        return Outcome(404, ok=False, error="no_such_action", action=name)
    conn = act["connection"]
    base = dict(slug=slug, action=name, viewer=viewer, connection=conn, params=params,
                dry_run=dry_run)

    def _audit(status, **kw):
        return audit(slug, name, viewer=viewer, connection=conn,
                     account=kw.pop("account", None), dry_run=dry_run, params=params,
                     status=status, **kw)

    if (act.get("who") or "viewers") == "managers" and not can_manage:
        aid = _audit("refused", error="managers only")
        return Outcome(403, ok=False, error="managers_only", audit_id=aid,
                       detail="only this app's managers may run this action")
    if len(json.dumps(params, default=str)) > MAX_PARAMS_BYTES:
        return Outcome(413, ok=False, error="params_too_large")

    grant = viewer_grant(viewer, conn, slug=slug, action=name)
    if grant is None:
        aid = _audit("needs_connect")
        return Outcome(409, ok=False, needs_connect=needs_connect(conn), audit_id=aid)

    if act.get("executor"):
        mod = executors()[act["executor"]]
        try:
            cred = mod.load_credential(Path(grant.token_path))
        except ValueError as e:
            aid = _audit("needs_connect", error=str(e))
            return Outcome(409, ok=False, audit_id=aid,
                           needs_connect=needs_connect(conn, reason=str(e)))
        account = cred.get("account")
        effect = mod.OPS[act["op"]]["effect"]
        scope = effective_scope(conn, account) if effect == "write" else None
        if effect == "write" and not scope:
            aid = _audit("refused", account=account, error="no write scope")
            return Outcome(403, ok=False, error="out_of_scope", audit_id=aid,
                           detail=(f"no write scope is configured for '{conn}' — a super "
                                   "admin sets one (python -m neo.domain.app_actions "
                                   "scope-set …)"))
        try:
            result = mod.execute(act["op"], params, cred=cred, scope=scope,
                                 dry_run=dry_run)
        except mod.ScopeError as e:
            aid = _audit("refused", account=account, error=str(e))
            return Outcome(403, ok=False, error="out_of_scope", detail=str(e), audit_id=aid)
        except mod.AuthError as e:
            aid = _audit("needs_connect", account=account, error=str(e))
            return Outcome(409, ok=False, audit_id=aid,
                           needs_connect=needs_connect(conn, reason=str(e)))
        except (mod.ExecError, ValueError) as e:
            aid = _audit("error", account=account, error=str(e))
            return Outcome(502 if isinstance(e, mod.ExecError) else 400, ok=False,
                           error="failed", detail=str(e), audit_id=aid)
        aid = _audit("dry_run" if dry_run and effect == "write" else "ok",
                     account=account, result=result)
        return Outcome(200, ok=True, dry_run=bool(dry_run and effect == "write"),
                       result=result, audit_id=aid, account=account)

    # --- a sandboxed script entry ---------------------------------------------
    hint = account_hint(Path(grant.token_path))
    if has_ceiling(conn) or domain_has_ceiling(hint.rpartition("@")[2]):
        aid = _audit("refused", error="script action on a scoped connection")
        return Outcome(403, ok=False, error="out_of_scope", audit_id=aid, detail=(
            f"'{conn}' has a write scope, which a sandboxed script holding the raw "
            "credential cannot be held to — declare an 'executor' action instead"))
    from neo.domain import app_runner  # noqa: WPS433
    run = runner or app_runner.run
    r = run(slug, requester=viewer, params={**params, "_dry_run": bool(dry_run)},
            entry=act["entry"], credential_slug=conn,
            timeout_s=int(act.get("timeout_s") or 120))
    # The answer goes to a page: no path on this server in it.
    here = str(getattr(r, "run_dir", "") or "")
    error, lines = app_runner.without_paths([r.error, r.log[-20:]], here)
    result, cards = app_runner.without_paths([r.result, r.cards], here, texts=False)
    status = "ok" if r.ok else (r.status or "error")
    aid = _audit(status, result=result, error=error)
    if not r.ok:
        return Outcome(502, ok=False, error=r.status, detail=error, audit_id=aid,
                       log=lines)
    return Outcome(200, ok=True, dry_run=bool(dry_run), result=result,
                   cards=cards, log=lines, audit_id=aid)


# --- operator CLI (super admin) -----------------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    p = argparse.ArgumentParser(prog="python -m neo.domain.app_actions")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scope-set")
    s.add_argument("connection")
    s.add_argument("--ou", action="append", default=[])
    s.add_argument("--device", action="append", default=[],
                   help="SERIAL or SERIAL=origin-OU")
    s.add_argument("--as", dest="actor", required=True)
    s.add_argument("--note", default="")
    g = sub.add_parser("scope-show")
    g.add_argument("connection")
    c = sub.add_parser("scope-clear")
    c.add_argument("connection")
    c.add_argument("--as", dest="actor", required=True)
    cs = sub.add_parser("ceiling-set", help="add or narrow a ceiling (--widen to loosen)")
    cs.add_argument("kind", choices=["connection", "domain"])
    cs.add_argument("key")
    cs.add_argument("--ou", action="append", default=[])
    cs.add_argument("--device", action="append", default=[],
                    help="SERIAL or SERIAL=origin-OU")
    cs.add_argument("--as", dest="actor", required=True)
    cs.add_argument("--note", default="")
    cs.add_argument("--widen", action="store_true",
                    help="allow LOOSENING an existing ceiling (operator only; audited)")
    cc = sub.add_parser("ceiling-clear", help="remove a ceiling (always needs --widen)")
    cc.add_argument("kind", choices=["connection", "domain"])
    cc.add_argument("key")
    cc.add_argument("--as", dest="actor", required=True)
    cc.add_argument("--widen", action="store_true")
    sub.add_parser("ceiling-list")
    lg = sub.add_parser("log")
    lg.add_argument("slug")
    lg.add_argument("--limit", type=int, default=20)
    a = p.parse_args(argv)
    try:
        def _devices(devs):
            serials, origins = [], {}
            for d in devs:
                s_, _, o = d.partition("=")
                serials.append(s_)
                if o:
                    origins[s_] = o
            return serials, origins
        if a.cmd == "ceiling-set":
            serials, origins = _devices(a.device)
            print(json.dumps(ceiling_set(a.kind, a.key, {
                "ou_roots": a.ou, "device_serials": serials, "device_origins": origins},
                actor=a.actor, note=a.note, widen=a.widen), indent=2))
        elif a.cmd == "ceiling-clear":
            print(json.dumps({"cleared": ceiling_clear(a.kind, a.key, actor=a.actor,
                                                       widen=a.widen)}))
        elif a.cmd == "ceiling-list":
            print(json.dumps(ceilings(), indent=2))
        elif a.cmd == "scope-set":
            serials, origins = [], {}
            for d in a.device:
                s_, _, o = d.partition("=")
                serials.append(s_)
                if o:
                    origins[s_] = o
            print(json.dumps(set_scope(a.connection, {
                "ou_roots": a.ou, "device_serials": serials,
                "device_origins": origins}, actor=a.actor, note=a.note), indent=2))
        elif a.cmd == "scope-show":
            print(json.dumps({"stored": stored_scope(a.connection),
                              "ceiling": ceiling_for(a.connection),
                              "effective": effective_scope(a.connection)}, indent=2))
        elif a.cmd == "scope-clear":
            print(json.dumps({"cleared": clear_scope(a.connection, actor=a.actor)}))
        elif a.cmd == "log":
            for r in audit_rows(a.slug, limit=a.limit):
                print(json.dumps(r, default=str))
    except (PermissionError, ValueError, CeilingsUnreadable) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
