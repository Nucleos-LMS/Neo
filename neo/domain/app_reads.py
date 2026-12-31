"""A record app READS the person's connected services, and only reads them.

An app's script runs in a sandbox that holds no key but the app's own. Some
apps need a figure from another service the person has connected (their ticket
system, their mailbox, their warehouse). This module is the only way they get
it: the record DECLARES what it reads, a person says yes to exactly that, and
Neo makes the call and hands back the answer. No key enters the sandbox.

The record field ``reads`` (at most 12 entries)::

    [{"name": "tickets",   "app": "<slug>", "paths": ["/list/*/task"]},
     {"name": "inbox",     "app": "<slug>", "paths": ["/users/a@b.c/messages"], "as": "org"},
     {"name": "warehouse", "app": "<slug>", "queries": true},   # always the org's
     {"name": "usage",     "ledger": "model_spend"},
     {"name": "alert",     "notify": ["me", "colleague@example.com"]}]

* ``paths``: GET only. ``*`` stands for ONE path segment.
* ``params``: the names of the search and filter values the script may add to those paths,
  ``[]`` for none. Left out, it may add any, and the yes says so.
* ``queries``: one read-only SQL statement at a time.
* ``as: org``: with the organisation's own identity instead of the person's.
  Only a super admin can switch that on; the same goes for ``queries`` (the
  warehouse is reached with the organisation's key) and ``ledger``.
* ``notify``: a push to these people. Each must be able to open the app.

What the yes is bound to
------------------------
The permission is ``connections`` (``org_apps.PERMISSIONS``). The yes is kept
with a digest of the record and the script. Change either and the yes no longer
counts, so an app cannot be approved as one thing and then become another. It
also belongs to the person who gave it: a run for anyone else reads nothing
(the app's stored result is how others see it).

In the script::

    app.fetch("tickets", "/list/42/task", page=0)   # the parsed answer
    app.query("warehouse", 7, "SELECT 1")           # {"columns", "rows"}
    app.saved("latest")                             # what this app stored before
    app.usage("usage", since=..., until=...)        # grouped ledger rows
    app.notify("alert", "Title", "Body")

A service answers only through its plugin's ``read`` / ``read_org`` /
``analytics_query`` hook (:mod:`neo.core.app_plugins`). A service without one
cannot be read here: some services change things on a GET, so "GET" alone is
not proof of a read, and each plugin vouches for its own paths.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from typing import Any

log = logging.getLogger("neo.app_reads")

PERMISSION = "connections"
MAX_READS = 12
MAX_PATHS = 12
MAX_ANSWER = 8 * 1024 * 1024
MAX_REQUEST = 64 * 1024
MAX_CALLS = 5000            # per run: a loop must end, a sweep must fit
MAX_NOTIFY = 10             # per run
MAX_AT_ONCE = 4             # answers being fetched at the same time, per run
LEDGERS = ("model_spend",)

_NAME = re.compile(r"[a-z][a-z0-9_]{1,40}")
_SEGMENT = re.compile(r"[A-Za-z0-9_.@:=,+~()'!$-]{1,600}")
_PARAM = re.compile(r"[A-Za-z0-9_$.\[\]-]{1,60}")
_EMAIL = re.compile(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+")
#: Fields that change nothing about what is read or where it goes.
_HARMLESS = frozenset({"display_name", "icon", "note", "category",
                       "key_help", "key_url", "port", "updated_at", "created_at"})


class ReadRefused(ValueError):
    """Not something this app may read. The text is safe to show the script."""


# --- the declaration ---------------------------------------------------------


def _segments(path: Any, *, pattern: bool) -> list[str]:
    """The path's segments, or ReadRefused. One spelling only: nothing encoded,
    no empty or dot segment, no query, so what is checked is what is sent."""
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 2000:
        raise ReadRefused("a path starts with / and is at most 2000 characters")
    segs = path[1:].split("/")
    for s in segs:
        if pattern and s == "*":
            continue
        if not _SEGMENT.fullmatch(s) or not s.strip("."):
            raise ReadRefused(f"path not accepted: {path[:120]!r}")
    return segs


def validate_reads(reads: Any) -> list[str]:
    """Reasons a ``reads`` value can't be stored ([] = fine)."""
    if not isinstance(reads, list) or len(reads) > MAX_READS:
        return [f"reads must be a list of at most {MAX_READS} entries"]
    errs: list[str] = []
    seen: set[str] = set()
    for i, r in enumerate(reads):
        where = f"reads[{i}]"
        if not isinstance(r, dict):
            errs.append(f"{where} must be an object")
            continue
        name = r.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            errs.append(f"{where}: name must be [a-z][a-z0-9_], 2-41 chars")
        elif name in seen:
            errs.append(f"{where}: the name {name!r} is used twice")
        else:
            seen.add(name)
        kinds = [k for k in ("paths", "queries", "ledger", "notify") if k in r]
        if len(kinds) != 1:
            errs.append(f"{where}: give exactly one of paths, queries, ledger, notify")
            continue
        kind = kinds[0]
        extra = set(r) - {"name", kind} - {"paths": {"app", "as", "params"}, "queries": {"app"}}.get(kind, set())
        if extra:
            errs.append(f"{where}: unknown field(s) {sorted(extra)}")
        if kind in ("paths", "queries"):
            if not isinstance(r.get("app"), str) or not _NAME.fullmatch(r["app"]):
                errs.append(f"{where}: app must be an app's slug")
            if r.get("as", "me") not in ("me", "org"):
                errs.append(f"{where}: as must be 'me' or 'org'")
        if "params" in r and kind == "paths":
            names = r["params"]
            if not isinstance(names, list) or len(names) > 30 or not all(
                    isinstance(n, str) and _PARAM.fullmatch(n) for n in names):
                errs.append(f"{where}: params must be a list of at most 30 plain names")
        if kind == "paths":
            ps = r["paths"]
            if not isinstance(ps, list) or not 1 <= len(ps) <= MAX_PATHS:
                errs.append(f"{where}: paths must be a list of 1 to {MAX_PATHS}")
                continue
            for p in ps:
                try:
                    segs = _segments(p, pattern=True)
                    if segs[0] == "*":
                        errs.append(f"{where}: a path cannot start with *")
                    elif r.get("as") == "org" and "*" in segs[:-1]:
                        errs.append(f"{where}: read as the organisation, only the last part of a "
                                    "path can be *: name whose data it is")
                except ReadRefused as e:
                    errs.append(f"{where}: {e}")
        elif kind == "queries" and r["queries"] is not True:
            errs.append(f"{where}: queries must be true")
        elif kind == "ledger" and r["ledger"] not in LEDGERS:
            errs.append(f"{where}: ledger must be one of {list(LEDGERS)}")
        elif kind == "notify":
            to = r["notify"]
            if not isinstance(to, list) or not 1 <= len(to) <= 20 or not all(
                    isinstance(t, str) and (t == "me" or _EMAIL.fullmatch(t)) for t in to):
                errs.append(f"{where}: notify must be 1 to 20 of 'me' or an email address")
    return errs


def needs_super(spec: dict | None) -> bool:
    return any(isinstance(r, dict) and _is_org(r) for r in (spec or {}).get("reads") or [])


def _is_org(r: dict) -> bool:
    return r.get("as") == "org" or "queries" in r or "ledger" in r


def describe(spec: dict | None) -> str:
    """What a person is saying yes to, spelled out."""
    out = []
    for r in (spec or {}).get("reads") or []:
        if not isinstance(r, dict):
            continue
        who = " as your organisation" if r.get("as") == "org" else ""
        if "paths" in r:
            names = r.get("params")
            extra = (", with any search or filter the script adds" if names is None else
                     ", with no search or filter" if not names else
                     ", with only these filters: " + ", ".join(map(str, names)))
            out.append(f"{r.get('app')}{who}: {', '.join(map(str, r['paths']))}{extra}")
        elif "queries" in r:
            out.append(f"{r.get('app')}{who}: any read-only query")
        elif "ledger" in r:
            out.append("everyone's AI usage totals")
        elif "notify" in r:
            out.append("send a notification to " + ", ".join(map(str, r["notify"])))
    from neo.domain.app_runner import egress_domains
    to = sorted(egress_domains(spec or {}))
    if out and to:
        out.append("it can also send data to " + ", ".join(to))
    if out and set((spec or {}).get("permissions") or []) & {"device_browser", "home_vm"}:
        # The page the script opens there goes past the list of sites above.
        out.append("it can open websites in your browser, and so send data to any site")
    writes = ((spec or {}).get("schedule") or {}).get("writes") or {}
    if out and writes:
        whom = ("everyone who can open it" if (writes.get("scope") or "user") != "user"
                else writes.get("viewer") or "the owner of this app")
        out.append(f"its runs store what they return in the app {writes.get('app') or (spec or {}).get('slug')}"
                   f", for {whom}")
    return "; ".join(out)


# --- the yes -----------------------------------------------------------------


def digest(spec: dict, source: str) -> str:
    """Everything that decides what is read and where it can go."""
    body = {k: v for k, v in (spec or {}).items()
            if not k.startswith("_") and k not in _HARMLESS}
    raw = json.dumps([body, source or ""], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _table(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS app_read_grants ("
                 " slug TEXT PRIMARY KEY, digest TEXT NOT NULL,"
                 " granted_by TEXT NOT NULL, granted_at INTEGER NOT NULL)")


def _current(slug: str, spec: dict | None) -> str | None:
    from neo.domain import app_automations, org_apps
    spec = org_apps.get_spec(slug) if spec is None else spec
    auto = app_automations.get_automation(slug)
    if spec is None or not auto:
        return None
    return digest(spec, auto.get("source") or "")


def check_grant(slug: str, actor: str, seen: str | None = None) -> str:
    """Whether ``actor`` may say yes now; the digest their yes is bound to.
    ``seen`` is the digest of what they were shown: anything else is refused."""
    from neo.domain import org_apps
    spec = org_apps.get_spec(slug)
    if not (spec or {}).get("reads"):
        raise ValueError(f"'{slug}' names nothing to read: add 'reads' to its record first")
    now = _current(slug, spec)
    if now is None:
        raise ValueError(f"'{slug}' has no script yet: save it first, so the yes covers "
                         "what will really run")
    if needs_super(spec) and not org_apps._is_super(actor):
        raise PermissionError("only a super admin can let an app read as the organisation")
    if seen is not None and seen != now:
        raise ValueError(f"'{slug}' changed since you opened this page: reload it and "
                         "read again what it asks for")
    return now


def remember(conn, slug: str, actor: str, dig: str) -> None:
    """Store the yes, in the transaction that records the permission."""
    _table(conn)
    conn.execute("INSERT OR REPLACE INTO app_read_grants VALUES (?,?,?,?)",
                 (slug, dig, actor, int(time.time())))


def granter(slug: str, spec: dict | None = None, *, source: str | None = None) -> str | None:
    """Who said yes to the app as it stands now, or None."""
    from neo.domain import org_apps
    conn = org_apps._conn()
    try:
        _table(conn)
        row = conn.execute("SELECT digest, granted_by FROM app_read_grants WHERE slug = ?",
                           (slug,)).fetchone()
        ok = conn.execute("SELECT 1 FROM org_app_permissions WHERE slug = ? AND permission = ?"
                          " AND granted_by = ?",
                          (slug, PERMISSION, row["granted_by"])).fetchone() if row else None
        conn.commit()
    finally:
        conn.close()
    if not ok:
        return None
    if source is not None:
        now = digest(spec or {}, source)
    else:
        now = _current(slug, spec)
    return row["granted_by"] if now == row["digest"] else None


# --- the reads ---------------------------------------------------------------

_SQL_START = re.compile(r"\s*(select|with|show|explain)\b", re.I)
_SQL_WRITES = re.compile(
    r"\b(insert|update|delete|merge|replace|drop|alter|create|truncate|grant|revoke|call|copy|"
    r"into|execute|exec|do|set|lock|vacuum|attach|load|pg_\w+|lo_\w+|dblink\w*|nextval|setval|"
    r"set_config|\w+_to_xml\w*|ts_stat|ts_rewrite|crosstab\w*|connectby|xpath_table|load_file|load_extension|xp_\w+|sleep|benchmark)\b"
    r"|\bu&\s*[\"']", re.I)         # a name spelled in escapes hides from the words above


def read_only_sql(sql: Any) -> str:
    """The statement, or ReadRefused unless it can only read. Words inside
    quotes count too: refusing a harmless query is the cheap mistake."""
    if not isinstance(sql, str) or len(sql) > 20_000:
        raise ReadRefused("sql must be text of at most 20000 characters")
    if (not _SQL_START.match(sql) or ";" in sql or "{{" in sql or "[[" in sql
            or _SQL_WRITES.search(sql)):
        raise ReadRefused("only one plain SELECT, without a semicolon, can be run")
    return sql


def _params(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 30:
        raise ReadRefused("params must be an object of at most 30 values")
    for k, v in raw.items():
        vals = v if isinstance(v, list) else [v]
        if len(vals) > 100 or not all(
                x is None or isinstance(x, (str, int, float, bool)) for x in vals):
            raise ReadRefused(f"param {k!r} must be a plain value or a list of them")
    return raw


def _no_own_codes(answer: Any) -> Any:
    """Never one of Neo's own sign-in, setup or reset mails: a turn can run an
    app and read what it prints, so the rule for turns holds here too."""
    from neo.domain import own_codes
    try:
        return own_codes.scrub(answer)
    except own_codes.Refused as e:
        raise ReadRefused(str(e)) from None


class Reader:
    """The answers for ONE run. ``person`` is the one who said yes."""

    def __init__(self, slug: str, spec: dict, person: str, source: str = ""):
        self.slug, self.spec, self.person, self.source = slug, spec, person, source
        self._by_name = {r["name"]: r for r in spec.get("reads") or []}
        self._calls = self._notes = 0
        self._lock = threading.Lock()

    def _entry(self, name: Any, kind: str) -> dict:
        r = self._by_name.get(name) if isinstance(name, str) else None
        if r is None or kind not in r:
            raise ReadRefused(f"this app's record names no {kind} read called {str(name)[:60]!r}")
        return r

    def _org_ok(self, r: dict) -> None:
        """Asked at every read: a super admin who no longer is one reads nothing."""
        from neo.domain import org_apps
        if _is_org(r) and not org_apps._is_super(self.person):
            raise ReadRefused("only a super admin's app can read as the organisation")

    def fetch(self, name: Any, path: Any, params: Any = None) -> Any:
        r = self._entry(name, "paths")
        self._org_ok(r)
        segs = _segments(path, pattern=False)
        if not any(len(p) == len(segs) and all(a in ("*", b) for a, b in zip(p, segs))
                   for p in (_segments(x, pattern=True) for x in r["paths"])):
            raise ReadRefused(f"{path[:120]!r} is not one of the paths of {name!r}")
        params = _params(params)
        odd = set(params) - set(r["params"]) if "params" in r else ()
        if odd:
            raise ReadRefused(f"{sorted(odd)[0][:60]!r} is not one of the params of {name!r}")
        from neo.core import app_plugins
        if r.get("as") == "org":
            fn = app_plugins.hook(r["app"], "read_org")
            if fn is None:
                raise ReadRefused(f"{r['app']} has no organisation-wide read")
            return _no_own_codes(fn(path, params, person=self.person))
        fn = app_plugins.hook(r["app"], "read")
        if fn is None:
            raise ReadRefused(f"{r['app']} cannot be read by other apps")
        return _no_own_codes(fn(self.person, path, params))

    def query(self, name: Any, database: Any, sql: Any) -> Any:
        r = self._entry(name, "queries")
        self._org_ok(r)
        if isinstance(database, bool) or not isinstance(database, (int, str)):
            raise ReadRefused("database must be a number or a name")
        sql = read_only_sql(sql)
        from neo.core import app_plugins
        fn = app_plugins.hook(r["app"], "analytics_query")
        if fn is None:
            raise ReadRefused(f"{r['app']} answers no queries")
        return fn(database, sql)

    def saved(self, key: Any) -> Any:
        """What this app stored earlier, where its own schedule writes. JSON
        when it is JSON, else the text; None when nothing is there. Never
        another app's data: the yes does not mention it."""
        from neo.domain import app_ui
        writes = (self.spec.get("schedule") or {}).get("writes") or {}
        if (writes.get("app") or self.slug) != self.slug:
            raise ReadRefused("an app reads back only its own stored data")
        raw = app_ui.data_get(self.slug, str(key),
                              scope=writes.get("scope") or "user", viewer=self.person)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    def usage(self, name: Any, since: Any, until: Any = None) -> Any:
        r = self._entry(name, "ledger")
        self._org_ok(r)
        return _store().model_spend_groups(
            since=int(since), until=None if until is None else int(until))

    def notify(self, name: Any, title: Any, body: Any = "") -> int:
        r = self._entry(name, "notify")
        from neo.domain import org_apps
        with self._lock:
            self._notes += 1
            if self._notes > MAX_NOTIFY:
                raise ReadRefused(f"at most {MAX_NOTIFY} notifications per run")
        from neo.web.routes.push import notify_user
        sent, store = 0, _store()
        for who in dict.fromkeys(self.person if t == "me" else t.lower() for t in r["notify"]):
            if not org_apps.can_view(self.slug, who):
                log.info("app_reads: %s may not notify someone who cannot open it", self.slug)
                continue
            notify_user(store, who, str(title)[:200], str(body or "")[:500],
                        url=f"/app/apps/{self.slug}")
            sent += 1
        return sent

    VERBS = {"fetch": ("name", "path", "params"), "query": ("name", "database", "sql"),
             "saved": ("key",), "usage": ("name", "since", "until"),
             "notify": ("name", "title", "body")}

    def call(self, verb: str, body: dict) -> Any:
        if verb not in self.VERBS:
            raise ReadRefused("unknown request")
        with self._lock:
            self._calls += 1
            if self._calls > MAX_CALLS:
                raise ReadRefused(f"at most {MAX_CALLS} reads per run")
        # The yes can be taken back, given by someone else, or given to a newer
        # version of the app, during a run.
        from neo.domain import org_apps
        if (not org_apps.can_manage(self.slug, self.person)
                or granter(self.slug) != self.person
                or granter(self.slug, self.spec, source=self.source) != self.person):
            raise ReadRefused("the permission to read connected services was taken back")
        return getattr(self, verb)(**{k: body[k] for k in self.VERBS[verb] if k in body})


def _store():
    from neo.core import paths
    from neo.core.storage import Store
    return Store.system(Path(paths.state_db_path()), reason="app_reads")


class ReadDoor:
    """The loopback address a run asks at (the shape of ``home_vm.VmRelay``).
    ``ReadDoor(None)`` opens nothing and has an empty ``url``."""

    def __init__(self, reader: Reader | None, host: str = "127.0.0.1"):
        self.reader, self.host, self.url, self._srv = reader, host, "", None

    def __enter__(self) -> "ReadDoor":
        if self.reader is None:
            return self
        from neo.domain.app_egress_proxy import _Server
        reader, key = self.reader, secrets.token_urlsafe(24)
        gate = threading.BoundedSemaphore(MAX_AT_ONCE)

        class _H(BaseHTTPRequestHandler):
            timeout = 30                # a caller that stops sending is dropped

            def log_message(self, *a):  # quiet
                pass

            def do_POST(self):          # noqa: N802
                code, out = 200, {}
                try:
                    given, _, verb = self.path.strip("/").partition("/")
                    if not secrets.compare_digest(given.encode(), key.encode()):
                        raise ReadRefused("unknown request")
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 <= n <= MAX_REQUEST:
                        raise ReadRefused("request too large")
                    body = json.loads(self.rfile.read(n) or b"{}")
                    with gate:
                        out = {"ok": True, "value": reader.call(
                            verb, body if isinstance(body, dict) else {})}
                        data = json.dumps(out, default=str).encode()
                    if len(data) > MAX_ANSWER:
                        raise ReadRefused(f"the answer is over {MAX_ANSWER // 2**20} MB: ask for less")
                except (ReadRefused, TypeError, ValueError, KeyError) as e:
                    code, out = 400, {"ok": False, "error": str(e)[:500]}
                except Exception as e:  # noqa: BLE001 - never hang up on the sandbox
                    log.warning("app_reads: %s failed for %s: %s", verb[:20], reader.slug,
                                type(e).__name__)
                    code, out = 502, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}"}
                if code != 200:
                    data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._srv = _Server((self.host, 0), _H)
        self.url = f"http://{self.host}:{self._srv.server_address[1]}/{key}"
        threading.Thread(target=self._srv.serve_forever, daemon=True,
                         name="app-read-door").start()
        return self

    def __exit__(self, *exc) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


def reader_for(slug: str, spec: dict, auto: dict, person: str | None) -> Reader | None:
    """The reader for a run, or None: no yes to THIS script and record, or the
    run is for someone other than the person who gave it."""
    from neo.domain import org_apps
    if not spec.get("reads") or PERMISSION not in (spec.get("permissions") or []) or not person:
        return None
    who = granter(slug, spec, source=auto.get("source") or "")
    if who is None or who != person.strip().lower() or not org_apps.can_manage(slug, who):
        return None
    return Reader(slug, spec, who, auto.get("source") or "")
