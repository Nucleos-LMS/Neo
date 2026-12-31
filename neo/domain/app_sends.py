"""Apps and connected services for a turn: reading passes, writing asks.

The key stays in the service. A turn names an app by its slug and says method
and path; the service opens the person's own connection, and

* ``app.get`` answers a call that only reads,
* ``app.request`` holds any other call and makes it once, after the yes,
* ``app.run`` runs an app's script, ``app.approve`` accepts what a turn changed
  on an app. Pushing commits is ``app.push`` in neo/domain/git_push.py.

One path for every app. What is special to a shipped service is in its own
module (neo/core/service_api.py). For an app that is only a record nothing can
call a write harmless, and a GET that names an action asks as well.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from neo.core import app_plugins, net_reach, service_send as S
from neo.core.service_api import ServiceApi, Session

log = logging.getLogger("neo.app_sends")

TIMEOUT_S = 60
MAX_ANSWER = 25 * 1024 * 1024
MAX_KEPT_ANSWER = 512 * 1024        # what a write's row keeps
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")

#: Words that make a GET on a record app an action.
_VERBS = frozenset("""
    activate add approve archive assign ban block book buy call cancel charge clear close
    complete confirm copy create deactivate decline delete deploy destroy disable dismiss
    do email enable erase exec execute forward grant import insert invite invoke join kick
    kill launch leave lock logout mail merge message move mute notify off on open order pay
    ping play post publish purchase purge push put reboot refund register reject remove
    rename reply reset restart restore resume revoke run save schedule send set share shutdown
    sms start stop submit subscribe switch text toggle transfer trash trigger turn tweet
    unarchive unassign unblock uninstall unlock unpublish unsubscribe update upload vote
    wipe withdraw write""".split())
_ACTION_KEYS = frozenset("_method method action act cmd command op operation do mutation "
                         "x-http-method-override".split())
_KEY_WORDS = frozenset("token tokens secret secrets credential credentials password passwords "
                       "apikey apikeys keys".split())
_KEY_TEXT = re.compile(r"(api|access|private|secret|signing|ssh|deploy|encryption)[_-]?keys?|token|secret|passw|credential", re.I)
#: Names of a place in a list, not of a key.
_PAGE_NAME = re.compile(r"(page|next|sync|continuation|cursor|start|skip|pagination|resumption)[_-]?token|max[_-]?tokens", re.I)
#: A verb written together with its object: /deleteuser, /sendsms. Not
#: "updated", "senders" or "cancellation".
_JOINED_VERB = re.compile(
    r"(delete|remove|send|create|update|cancel|disable|enable|revoke|destroy|publish|approve|trigger|"
    r"execute|reset|archive|invite|transfer)(?!(ers?|ing|ings|able|ation|ations|lation|lations|ments?|ed|led|ling|red|ring|d(at|by|since|on))$)[a-z]{3,}")


# --- the call, checked and put in one form ----------------------------------

def _words(text: str) -> list[str]:
    """Split at capitals, and also without them: a server may ignore case."""
    return ([w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", text)]
            + re.findall(r"[a-z]+", text.lower()))


def _decoded(text: str) -> str:
    for _ in range(6):
        once = urllib.parse.unquote(text)
        if once == text:
            return text
        text = once
    raise S.Refused("bad_path", "the path is encoded too many times")


def _pairs(params: Any) -> list[list[str]]:
    def text(v: Any) -> str:
        return ("true" if v else "false") if isinstance(v, bool) else str(v)
    if not params:
        return []
    items = list(params.items()) if isinstance(params, dict) else params
    out: list[list[str]] = []
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise S.Refused("bad_params", "params must be an object or a list of [name, value]")
        k, v = item
        for one in v if isinstance(v, (list, tuple)) else [v]:
            if one is not None:
                if isinstance(one, (dict, list)):
                    raise S.Refused("bad_params", f"{k}: a parameter is text or a number")
                out.append([str(k), text(one)])
    return out


def _call_of(request: dict) -> dict:
    """The request in the one form that is judged, shown, frozen and sent."""
    if not isinstance(request, dict):
        raise S.Refused("bad_request", "the request must be an object")
    slug = str(request.get("slug") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", slug):
        raise S.Refused("bad_app", "say which app: slug")
    method = str(request.get("method") or "GET").upper()
    if method not in METHODS:
        raise S.Refused("bad_method", f"method must be one of {', '.join(METHODS)}")
    raw = str(request.get("path") or "")
    plain = _decoded(raw.partition("?")[0])
    if ("://" in raw.partition("?")[0] or raw.startswith("//") or "#" in raw or "\\" in plain
            or any(ord(c) < 32 or ord(c) == 127 for c in plain)
            or any(seg.partition(";")[0].strip() in (".", "..") for seg in plain.split("/"))
            or "//" in raw.partition("?")[0].lstrip("/")):
        raise S.Refused("bad_path", "the path must be a plain path on the app's own address")
    path, _, query = raw.partition("?")
    params = [list(p) for p in urllib.parse.parse_qsl(query, keep_blank_values=True)]
    account = str(request.get("account") or "").strip() or None
    return {"slug": slug, "method": method,
            "path": "/" + urllib.parse.quote(path.lstrip("/"), safe="/%:@!$&'()*+,;=~-._"),
            "params": params + _pairs(request.get("params")),
            "json": request.get("json"), "account": account}


# --- the connection ----------------------------------------------------------

def _shipped(slug: str) -> bool:
    from neo.core.integrations_registry import REGISTRY
    return any(i.slug == slug for i in REGISTRY)


def _api(slug: str) -> ServiceApi | None:
    """The shipped module's own word. Only for a slug that ships with Neo, so
    no record can point at a module."""
    if _shipped(slug) or _seeded(slug):
        for name in (f"neo.domain.{slug}", f"neo.domain.{slug}_app"):
            if find_spec(name):
                api = getattr(import_module(name), "SERVICE_API", None)
                if isinstance(api, ServiceApi):
                    return api
    if not _shipped(slug) and _neos_record(slug):
        make = app_plugins.hook(slug, "service_api")
        api = make() if make else None
        return api if isinstance(api, ServiceApi) else None
    return None


def _neos_own(slug: str) -> bool:
    """The record is still Neo's own. One that somebody registered under the
    same name gets no shipped rule."""
    from neo.domain import org_apps
    return org_apps._owner_of(slug) == org_apps.SYSTEM_OWNER


def _neos_record(slug: str) -> bool:
    return slug in app_plugins.shipped_slugs() and _neos_own(slug)


def _seeded(slug: str) -> bool:
    """A record that Neo files itself, for a module that ships (Buffer)."""
    from neo.domain import app_seed
    return slug in app_seed.seeds() and _neos_own(slug)


def _open(caller: S.Caller | S.Held, slug: str, account: str | None) -> Session:
    from neo.core import connections, integrations_registry as reg
    from neo.domain import app_client, org_apps
    who = caller.requester
    api = _api(slug)
    try:
        if api is not None:
            if not _shipped(slug):
                org_apps.require_approved(slug)
            grant = connections.credentials_for(who, slug, action="app_sends", account=account,
                                                task_number=caller.task_number)
            if grant.deny_reason:
                raise S.Refused("denied", grant.deny_reason, 403)
            if grant.requires_approval:
                raise S.Refused("needs_approval", connections.needs_owner_yes(slug), 403)
            return api.open(who, account)
        if account:
            raise S.Refused("bad_account", f"{slug} has one connection per person, no account names")
        c = app_client.AppClient.for_person(who, slug, action="app_sends",
                                            task_number=caller.task_number, in_service=True)
        # After the record was read, so a change in between is seen.
        # A shipped app's record is Neo's until a task edits it.
        if not c.pinned:
            org_apps.require_approved(slug, "record" if _shipped(slug) else None)
        return Session(c._i.display_name, c.base,
                       reg.auth_header_for(c._i.auth_header_style, c._key), (c._key,),
                       public_only=c.public_only)
    except S.Refused:
        raise
    except app_client.AppNotFound as e:
        raise S.Refused("not_found", str(e), 404) from None
    except app_client.AppNotConnected as e:
        raise S.Refused("not_connected", str(e), 409) from None
    except org_apps.Unapproved as e:
        raise S.Refused("app_changed", str(e), 409) from None
    except app_client.AppPinBroken as e:
        raise S.Refused("pinned_version", str(e), 409) from None
    except (app_client.AppClientError, connections.CredentialDenied) as e:
        raise S.Refused("denied", str(e), 403) from None
    except Exception as e:  # noqa: BLE001 - a wrapper's own "not connected"
        if type(e).__name__.endswith("Disabled"):
            raise S.Refused("not_connected", f"{slug} is not connected for you", 409) from None
        log.warning("app_sends: %s could not be opened (%s)", slug, type(e).__name__)
        raise S.Refused("not_connected", f"{slug} could not be opened", 409) from None


# --- one HTTP call -----------------------------------------------------------

class _SameHost(urllib.request.HTTPRedirectHandler):
    """The key goes to the app's own host only, and a write is never repeated."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if req.get_method() in ("GET", "HEAD") and (a.scheme, a.netloc) == (b.scheme, b.netloc):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


def _http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    """The one seam that tests replace. Raises OSError when there is no answer."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with net_reach.opener(_SameHost()).open(req, timeout=TIMEOUT_S) as r:
            return r.getcode(), r.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_ANSWER + 1)


def _http_public(method: str, url: str, headers: dict[str, str],
                 body: bytes | None) -> tuple[int, bytes]:
    """The same for an address a person typed: never into the server's network."""
    from neo.core import public_http
    return public_http.request(method, url, headers, body, timeout=TIMEOUT_S)


def _scrub(text: str, secrets: tuple[str, ...] | list[str]) -> str:
    for s in sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True):
        for form in {s, urllib.parse.quote(s, safe=""), json.dumps(s)[1:-1]}:
            text = text.replace(form, "[key removed]")
    return text


def _url(session: Session, call: dict) -> str:
    base = session.base.rstrip("/")
    if urllib.parse.urlsplit(base).scheme not in ("https", "http"):
        raise S.Refused("bad_app", "the app has no web address")
    query = urllib.parse.urlencode([tuple(p) for p in call["params"]])
    return base + call["path"] + (f"?{query}" if query else "")


def _do(session: Session, call: dict) -> dict:
    headers = {"Accept": "application/json", **session.headers}
    body = None
    if call["json"] is not None:
        body = json.dumps(call["json"]).encode()
        headers["Content-Type"] = "application/json"
    send = _http_public if session.public_only else _http
    status, raw = send(call["method"], _url(session, call), headers, body)
    if len(raw) > MAX_ANSWER:
        return {"status": status, "body": None, "note": "the answer was too large to pass on"}
    text = _scrub(raw.decode("utf-8", "replace"), session.secrets)
    try:
        return {"status": status, "body": json.loads(text) if text.strip() else None}
    except ValueError:
        return {"status": status, "body": text}


# --- judging -----------------------------------------------------------------

def _said_to_read(slug: str, forms: set[str], params: list[list[str]]) -> str:
    """"" when the app's record, as a person approved it, lists this path as
    one that only reads and every parameter with it, else what is not listed.
    GET alone says nothing: some services act on one, and a parameter can turn
    a read into an act (/lights?on=true)."""
    from neo.domain import org_apps
    said = (org_apps.get_spec(slug) or {}).get("read_paths")
    if org_apps.unapproved(slug):
        raise S.Refused("app_changed", str(org_apps.Unapproved(slug)), 409)
    rules = []
    for r in said if isinstance(said, list) else []:
        if isinstance(r, str) and org_apps.READ_PATH_RE.fullmatch(r):
            path, _, names = r.partition("?")
            rules.append((re.compile("".join(
                "(/.+)?" if part == "**" else "/[^/]+" if part == "*" else "/" + re.escape(part)
                for part in path.split("/")[1:])), set(names.split("&")) if names else set()))
    given = {k for k, _ in params}
    allowed = [[names for rule, names in rules if rule.fullmatch(f)] for f in forms]
    if not all(allowed):
        return "the app's record does not list this path under read_paths"
    if not all(any(given <= names for names in one) for one in allowed):
        return ("the app's record does not list these parameters for this path under read_paths: "
                + ", ".join(sorted(given)))
    return ""


def _why_ask(call: dict, api: ServiceApi | None) -> str:
    """"" for a call that only reads, else why the person is asked."""
    method, path = call["method"], call["path"]
    # As written and as the provider will read it: %73etting is setting.
    # Some servers also drop what follows a ";" in a segment.
    plain = re.sub(r"/{2,}", "/", _decoded(path))
    forms = {path, plain, re.sub(r"/{2,}", "/", re.sub(r";[^/]*", "", plain))}
    reads = (all(api.only_reads(method, p, call["json"]) for p in forms) if api is not None
             else method in ("GET", "HEAD"))
    if not reads:
        return "it can change something"
    if method in ("GET", "HEAD") and call["json"] is not None:
        return "it sends a body"
    if any(k.lower() in _ACTION_KEYS or re.search(r"\bmutation\b", v) for k, v in call["params"]):
        return "it names an action"
    if api is not None:
        keys = api.gives_keys and any(re.match(api.gives_keys, p, re.I) for p in forms)
        return "its answer holds a key" if keys else ""
    words = _words(_decoded(path))
    if _VERBS & set(words) or any(_JOINED_VERB.fullmatch(w) for w in words):
        return "it names an action"
    # Parameters as well: ?fields=id, api_key. Text with spaces is a search.
    said = [_PAGE_NAME.sub("", k) for k, _ in call["params"]]
    said += [v for v in (re.sub(r"\s*,\s*", ",", v.strip()) for _, v in call["params"]) if not re.search(r"\s", v)]
    if (_KEY_WORDS & set(words) or _KEY_TEXT.search(_decoded(path))
            or any(_KEY_TEXT.search(x) for x in said)):
        return "its answer may hold a key, which Neo's task would then see"
    return _said_to_read(call["slug"], forms, call["params"])


def _read(caller: S.Caller, call: dict) -> dict:
    """A call that only reads. A key that ran out is renewed once."""
    api = _api(call["slug"])
    out = _do(_open(caller, call["slug"], call["account"]), call)
    if out["status"] == 401 and api and api.renew and api.renew(caller.requester, call["account"]):
        out = _do(_open(caller, call["slug"], call["account"]), call)
    return out


def _get(caller: S.Caller, args: dict) -> dict:
    call = _call_of(args)
    why = _why_ask(call, _api(call["slug"]))
    if why:
        raise S.Refused("asks", f"this call needs the person's yes, because {why}: use app.request", 403)
    try:
        return _read(caller, call)
    except OSError as e:
        raise S.Refused("no_answer", f"{call['slug']} did not answer ({type(e).__name__})", 502) from None


def _info(caller: S.Caller, args: dict) -> dict:
    """Facts for the turn's helpers. Not connected is an answer, not an error."""
    call = _call_of({"slug": (args or {}).get("slug"), "account": (args or {}).get("account")})
    try:
        s = _open(caller, call["slug"], call["account"])
    except S.Refused as e:
        return {"connected": False, "code": e.code, "message": str(e)}
    return {"connected": True, "display_name": s.display, "base": s.base, "facts": s.facts}


# --- app.request -------------------------------------------------------------

def _lines(value: Any, at: str) -> list[tuple[str, str]]:
    """Every leaf, the empty and false ones too."""
    if isinstance(value, dict) and value:
        return [x for k, v in value.items() for x in _lines(v, f"{at}.{k}" if at else str(k))]
    if isinstance(value, list) and value:
        return [x for i, v in enumerate(value) for x in _lines(v, f"{at}[{i}]")]
    return [(at or "Body", value if isinstance(value, str) and value else
             "(empty text)" if value == "" and isinstance(value, str) else json.dumps(value))]


_DOES = {"GET": "Calls", "HEAD": "Calls", "POST": "Creates, sends or changes something (POST)",
         "PUT": "Writes over something (PUT)", "PATCH": "Changes something (PATCH)",
         "DELETE": "DELETES something (DELETE)"}


def _host(session: Session) -> str:
    return urllib.parse.urlsplit(session.base).netloc


def _prepare_request(caller: S.Caller, request: dict, files: list[S.File]) -> S.Prepared:
    call = _call_of(request)
    if files:
        raise S.Refused("no_files", "this path sends no files")
    api = _api(call["slug"])
    why = _why_ask(call, api)
    session = _open(caller, call["slug"], call["account"])
    show = [("App", f"{session.display} ({call['slug']})"), ("What it does", _DOES[call["method"]]),
            ("Address", session.base.rstrip("/") + call["path"])]
    if "key" in why or "read_paths" in why:
        show.append(("Careful", f"This asks because {why}."))
    if api is not None:
        def get(path: str) -> Any:
            out = _read(caller, _call_of({"slug": call["slug"], "path": path, "account": call["account"]}))
            return out["body"] if out["status"] == 200 and isinstance(out["body"], dict) else {}
        try:
            show += [(a, b) for a, b in api.describe(get, call["method"], call["path"], call["json"]) if b]
        except Exception as e:  # noqa: BLE001 - the ids are shown either way
            log.info("app_sends: no names for %s (%s)", call["slug"], type(e).__name__)
            show.append(("Note", "Neo could not look up the names behind the ids"))
    show += [(f"Parameter {k}", v or "(empty text)") for k, v in call["params"]]
    if call["json"] is not None:
        show += _lines(call["json"], "")
    return S.Prepared(
        account=f"{session.display} connection used for {caller.requester}"
                + (f" ({call['account']})" if call["account"] else ""),
        recipients=[f"{session.display} at {_host(session)}"],
        content={"call": call, "base": session.base}, show=show,
        title=f"{_DOES[call['method']].split(' (')[0]} in {session.display}")


def _perform_request(held: S.Held) -> dict:
    call = held.content["call"]
    try:
        session = _open(held, call["slug"], call["account"])
    except S.Refused as e:
        raise S.NotSent(str(e)) from None
    if session.base != held.content["base"]:
        raise S.NotSent("The app's address changed after the yes.")
    try:
        out = _do(session, call)
    except urllib.error.URLError as e:
        if isinstance(e.reason, (ConnectionRefusedError, socket.gaierror)):
            raise S.NotSent(f"{session.display} could not be reached.") from None
        raise
    status = out["status"]
    if 400 <= status < 500 and status not in (408, 409, 425, 499):
        raise S.NotSent(f"{session.display} refused it (HTTP {status}): {json.dumps(out['body'])[:300]}")
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    if len(json.dumps(out)) > MAX_KEPT_ANSWER:
        out = {"status": status, "body": None, "note": "done; the answer was too large to pass on"}
    return out


# --- an app that a turn changed ----------------------------------------------

_SHOWN_FILES = 120_000


def _tables():
    from neo.domain import app_automations, app_ui
    app_automations._conn().close()             # makes its own tables
    return app_ui._conn()


def _snapshot(slug: str, locked: Any = None) -> dict:
    """What an app is right now, read in one transaction (``locked``: the
    caller's own, already begun)."""
    from neo.domain import org_apps
    conn = locked or _tables()
    try:
        if locked is None:
            conn.execute("BEGIN")
        row = conn.execute("SELECT spec_json FROM org_apps WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            raise S.Refused("not_found", f"no app named {slug!r}", 404)
        auto = conn.execute("SELECT source, kind FROM app_automations WHERE slug = ?",
                            (slug,)).fetchone()
        files = conn.execute("SELECT path, content, sha256, bytes FROM app_ui_files WHERE slug = ? "
                             "ORDER BY path", (slug,)).fetchall()
        spec = {k: v for k, v in json.loads(row[0]).items() if not k.startswith("_")}
        body = {"spec": {k: v for k, v in spec.items() if k != "port"},
                "stamp": list(org_apps.record_stamp(slug, conn) or ()),
                "script": auto[0] if auto else None, "kind": auto[1] if auto else None,
                "files": [[f[0], hashlib.sha256(_bytes(f[1])).hexdigest()] for f in files]}
        return {"digest": hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
                "spec": spec, "source": body["script"], "kind": body["kind"],
                "changed": org_apps.unapproved(slug, conn),
                "files": [(f[0], _bytes(f[1])) for f in files]}
    finally:
        if locked is None:
            conn.close()


def _bytes(content: Any) -> bytes:
    return content.encode() if isinstance(content, str) else bytes(content or b"")


def _show_app(snap: dict, *, with_files: bool) -> list[tuple[str, str]]:
    show = [(f"Record: {at}", text) for at, text in _lines(snap["spec"], "")]
    if snap["source"] is not None:
        show.append(("Script, in full", snap["source"]))
    if not with_files:
        return show
    hidden, left, texts = [], _SHOWN_FILES, []
    for path, data in snap["files"]:
        try:
            text = data.decode()
        except UnicodeDecodeError:
            text = None
        if text is None or len(text) > left or "\0" in text:
            hidden.append(f"{path} ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()[:16]})")
        else:
            left -= len(text)
            texts.append((f"File {path}", text or "(empty)"))
    if hidden:
        show.insert(0, ("NOT shown here", "Too large or not text, so look at these on the app's own page "
                                          "before you say yes: " + "; ".join(hidden)))
    return show + texts


def _key_goes_to(spec: dict) -> list[tuple[str, str]]:
    """Said apart from the record: there an address can look like another one."""
    from neo.core import integrations_registry as reg
    return [("A key typed for it goes to", reg.key_address(spec))] if spec.get("api_base_url") else []


def _may_manage(caller: S.Caller, slug: str) -> None:
    from neo.domain import org_apps
    if not org_apps.can_view(slug, caller.requester):
        raise S.Refused("not_found", f"no app named {slug!r}", 404)
    if not org_apps.can_manage(slug, caller.requester):
        raise S.Refused("owner_only", f"only an owner of {slug} can approve its changes", 403)


def _prepare_approve(caller: S.Caller, request: dict, files: list[S.File]) -> S.Prepared:
    from neo.domain import browser_rule
    slug = _call_of({"slug": request.get("slug")})["slug"]
    _may_manage(caller, slug)
    snap = _snapshot(slug)
    standing = bool(request.get("standing"))
    if standing and snap["source"] is None:
        raise S.Refused("no_script", f"{slug} has no script to run")
    if not snap["changed"] and not standing:
        raise S.Refused("nothing_to_approve", f"nothing on {slug} waits for approval")
    sites = browser_rule.app_sites(snap["spec"], snap["source"] or "")
    name = str(snap["spec"].get("display_name") or slug)
    show = [("App", f"{name} ({slug})"),
            ("What your yes does", "This app may use its stored key and run as written below."
             + (" Neo may also run it for you with ANY input, without asking again, until the "
                "record or the script changes." if standing and not sites else
                " Neo may also run it for you without input, without asking again, until the record "
                f"or the script changes. It can post on {', '.join(sites)}, so a run with input "
                "still asks." if standing else "")),
            ("Changed by Neo's task", ", ".join(snap["changed"]) or "nothing"),
            *_key_goes_to(snap["spec"]), *_show_app(snap, with_files=True)]
    from neo.domain import org_apps
    borrowed = org_apps.borrowed_key_names({**snap["spec"], "slug": slug})
    if borrowed:
        # Two different questions: what the app is, and whose key it may use.
        show.insert(1, ("Uses a key that is not its own", f"{', '.join(borrowed)}. " + (
            "This yes does not give the app that key. A super admin does that on the server: "
            f"tools/app_run.py {slug} --approve-key --as <their email>"
            if org_apps.borrowed_key_refusal(slug) else "A super admin has approved that.")))
    return S.Prepared(account=caller.requester, recipients=[f"the app {name} ({slug})"],
                      content={"slug": slug, "digest": snap["digest"], "standing": standing},
                      show=show, title=f"Approve the app {name}", ask_for_s=S.MAX_ASK_FOR_S)


def _perform_approve(held: S.Held) -> dict:
    from neo.domain import app_automations, org_apps
    slug = held.content["slug"]
    if not org_apps.can_manage(slug, held.requester):
        raise S.NotSent(f"You no longer manage {slug}.")
    conn = _tables()
    try:
        # The write lock first: nobody changes the app between look and clear.
        conn.execute("BEGIN IMMEDIATE")
        try:
            snap = _snapshot(slug, conn)
        except S.Refused as e:
            raise S.NotSent(str(e)) from None
        if snap["digest"] != held.content["digest"]:
            raise S.NotSent(f"{slug} was changed after you were asked. Ask again.")
        conn.execute("DELETE FROM app_unapproved WHERE slug = ?", (slug,))
        if held.content["standing"]:
            code = app_automations.code_digest(slug, snap["spec"], snap["source"], snap["kind"])
            conn.execute("INSERT OR REPLACE INTO app_standing_runs (slug, requester, code, params, "
                         "approved_at) VALUES (?,?,?,'*',?)", (slug, held.requester, code, int(time.time())))
        conn.commit()
    finally:
        conn.close()
    return {"approved": slug, "standing": held.content["standing"]}


# --- app.run -----------------------------------------------------------------

def _pin_for(slug: str, person: str) -> Any:
    from neo.domain import app_pins
    try:
        return app_pins.resolve(slug, person)
    except app_pins.PinBroken as e:
        raise S.Refused("pinned_version", str(e), 409) from None


def _standing(slug: str, person: str, code: str) -> bool:
    from neo.domain import org_apps
    conn = org_apps._conn()
    try:
        return conn.execute("SELECT 1 FROM app_standing_runs WHERE slug = ? AND requester = ? AND "
                            "code = ? AND params = '*'", (slug, person, code)).fetchone() is not None
    finally:
        conn.close()


def _prepare_run(caller: S.Caller, request: dict, files: list[S.File]) -> S.Prepared:
    from neo.domain import app_automations, browser_rule, org_apps
    slug = _call_of({"slug": request.get("slug")})["slug"]
    if not org_apps.can_view(slug, caller.requester):
        raise S.Refused("not_found", f"no app named {slug!r} for you", 404)
    pin = _pin_for(slug, caller.requester)
    if pin is None:
        snap = _snapshot(slug)
    else:                       # what a turn changed since is not in that version
        snap = {"spec": pin.spec, "source": (pin.auto or {}).get("source"),
                "kind": (pin.auto or {}).get("kind"), "changed": [], "files": []}
    if snap["source"] is None:
        raise S.Refused("no_script", f"{slug} has no script")
    params = request.get("params") or {}
    if not isinstance(params, dict):
        raise S.Refused("bad_params", "params must be an object")
    if snap["changed"] and not org_apps.can_manage(slug, caller.requester):
        # Someone else's app, changed by a turn: its owner looks at it first.
        raise S.Refused("app_changed", str(org_apps.Unapproved(slug)), 409)
    code = app_automations.code_digest(slug, snap["spec"], snap["source"], snap["kind"])
    name = str(snap["spec"].get("display_name") or slug)
    device = {k: str(request.get(k) or "") or None for k in ("device_host", "device")}
    show = [("App", f"{name} ({slug})"),
            ("What it does", "Runs the app's script once, with your own connection to it."),
            *([("Version", f"{pin.version}, which you fixed this app to")] if pin else []),
            *[(f"Input {a}", b) for a, b in (_lines(params, "") if params else [])]]
    if device["device"]:
        show.append(("Device", device["device"]))
    if device["device_host"]:
        from neo.domain import app_egress_proxy
        # The run may reach the whole site, not only the one address.
        show.append(("It may also send data to", f"{device['device_host']} and everything else on "
                                                 f"{app_egress_proxy.registrable(device['device_host'])}"))
    if snap["changed"]:
        show.append(("Changed by Neo's task", "This app was changed by Neo's task and nobody has approved "
                                              "that. Your yes covers this one run of the text below."))
        show += _show_app(snap, with_files=False)
    free = ""
    # On a site where a post can go out, the input can be what goes out.
    said = bool(params) and bool(browser_rule.app_sites(snap["spec"], snap["source"]))
    if not snap["changed"] and not files and not any(device.values()) and not said \
            and _standing(slug, caller.requester, code):
        free = f"standing approval for {slug}"
    return S.Prepared(account=caller.requester, recipients=[f"the app {name} ({slug})"],
                      content={"slug": slug, "params": params, "code": code, **device},
                      show=show, files=files, title=f"Run the app {name}", no_yes_needed=free)


def _secrets_of(person: str, slug: str, spec: dict, task: int) -> list[str]:
    from neo.domain import app_runner
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and len(v) >= 12 and "@" not in v and not v.startswith("http"):
            out.append(v)
    identity = app_runner._identity_for(person, slug, spec, task)
    walk({k: v for k, v in identity.items() if k in ("secret", "cookies", "api_key", "access_token")})
    return out


def _perform_run(held: S.Held) -> dict:
    from neo.domain import app_pins, app_runner
    c = held.content
    with tempfile.TemporaryDirectory(prefix="neo-app-files-") as d:
        paths = []
        for f in held.files:
            p = Path(d) / f.name
            if p.parent != Path(d) or f.name in (".", "..") or p.exists():
                raise S.NotSent(f"bad or repeated file name {f.name!r}")
            p.write_bytes(f.data)
            paths.append(str(p))
        res = app_runner.run(c["slug"], requester=held.requester, task_number=held.task_number,
                             params=c["params"], device_host=c["device_host"], device_id=c["device"],
                             files=paths, approved_code=c["code"])
    out = app_runner.public_result(res)
    if res.status == "refused":
        raise S.NotSent(out["error"] or "the app did not run")
    try:
        spec = app_pins.effective(c["slug"], held.requester)[0] or {}
    except app_pins.PinBroken:          # broken since the run: the stored key is still found
        spec = {}
    text = _scrub(json.dumps(out, default=str), _secrets_of(
        held.requester, c["slug"], spec, held.task_number))
    return json.loads(text)


S.register_read(S.ReadPath("app.get", _get))
S.register_read(S.ReadPath("app.info", _info))
S.register(S.SendPath("app.request", _prepare_request, _perform_request, "app"))
S.register(S.SendPath("app.approve", _prepare_approve, _perform_approve, "app"))
S.register(S.SendPath("app.run", _prepare_run, _perform_run, "app"))
