"""Which of Neo's own web routes a TURN may write to.

A turn's token signs it in as its person, so without this list every button in
the web app was the turn's to press: add someone to a task (which mails them),
share an app, publish a file, run a command on the person's own computer.

The rule for a write (anything but GET/HEAD/OPTIONS) is default deny:

* ``FREE``  the turn may call it. It stays with the person and Neo.
* ``ASK``   it reaches someone else or the person's own computer. The exact
            request is held by ``neo/core/service_send.py`` and runs after the
            person's yes, as it was shown.
* the rest  403. A new route is refused until somebody puts it on a list.

The gates inside the routes stay: being on ``FREE`` grants nothing more than
the person's own role.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional
from urllib.parse import quote

from neo.core.service_send import (Caller, Held, NotSent, Prepared, Refused,
                                   SendPath, register)

READ_METHODS = ("GET", "HEAD", "OPTIONS")
MAX_BODY = 200_000
MAX_FREE_BODY = 16_000_000        # the route has its own, smaller limit
RUN_FOR_S = 90
S = r"[^/]+"
# A task number, in plain digits only: a route also reads "+5" and "5.0" as 5, and
# the check for who else is in the thread must see the same number.
N = r"[0-9]+"


def _r(method: str, path: str) -> tuple[str, re.Pattern]:
    return method, re.compile(rf"^/api/{path}/?$")


FREE = (
    # Threads: open one, name it, tidy it. Posting is judged per thread below.
    _r("POST", "tasks"),
    _r("POST", rf"tasks/{N}/messages"),
    _r("PATCH", rf"tasks/{N}/(summary|title|star)"),
    # Drafts and cards. Editing one never sends it; the yes names the content.
    _r("PATCH", rf"tasks/{N}/drafts/{S}"),
    _r("DELETE", rf"tasks/{N}/drafts/{S}"),
    _r("DELETE", rf"tasks/{N}/drafts/{S}/schedule"),
    _r("POST", rf"tasks/{N}/drafts/{S}/attachments"),
    _r("DELETE", rf"tasks/{N}/drafts/{S}/attachments/{S}"),
    _r("POST", rf"tasks/{N}/actions/{S}/dismiss"),
    _r("POST", "reminders"),
    _r("PATCH", rf"reminders/{N}"),
    _r("DELETE", rf"reminders/{N}"),
    # App records. What an app may DO needs a person's yes elsewhere.
    _r("POST", "org/apps"),
    _r("PATCH", rf"org/apps/{S}"),
    _r("POST", rf"org/apps/{S}/(copy|archive|ask|chat)"),
    _r("POST", rf"apps/{S}/(ui/token|ui/restore)"),
    # Taking a permission away from an app; giving one is a person's own tap.
    _r("DELETE", rf"org/apps/{S}/permissions/{S}"),
    _r("PUT", rf"apps/{S}/(automation|ui/files/.+)"),
    _r("DELETE", rf"apps/{S}/ui/files/.+"),
    _r("POST", rf"bots/{S}/new-thread"),
    # Browsers: each step has its own gate (neo/domain/browser_rule.py).
    _r("POST", rf"browser-pane/{N}/(act|pilot|tabs|owned-tabs)"),
    _r("POST", rf"browser-pane/{N}/tabs/{S}/switch"),
    _r("POST", rf"browser-pane/{N}/owned-tabs/{S}/keep"),
    _r("DELETE", rf"browser-pane/{N}(/(tabs|owned-tabs)/{S})?"),
    _r("POST", rf"vm/{S}/(ensure|tabs|act|lease|reap|resize|vault|handoff|pilot)"),
    _r("POST", rf"vm/{S}/tabs/{S}/switch"),
    _r("DELETE", rf"vm/{S}/(lease|tabs/{S})"),
    # Recovery of the person's own desktop app; a fixed set of commands.
    _r("POST", rf"desktop/devices/{S}/(update|command)"),
    # Pausing a scheduled job; the route itself refuses a turn that turns one on.
    _r("POST", rf"scheduled-jobs/{S}/enabled"),
    _r("POST", "job-credentials(/revoke)?"),
    _r("POST", "engines/delegate"),
    _r("POST", "change-requests"),
    # The voice service speaks for a caller with the token of that call.
    _r("POST", rf"calls/{S}/(turn|end)"),
    _r("POST", rf"calls/{S}/turn/{S}/reply"),
    # These answer a turn themselves, with what to do instead.
    _r("POST", rf"org/apps/{S}/share"),
    _r("POST", rf"devices/{S}/share"),
)

# Nothing here may also be in turn_auth.HUMAN_TAP_ROUTES: a person's own tap is
# not a turn's to ask for. _prepare refuses such a route whatever this says.
ASK = (
    (*_r("POST", "access-requests"), "Ask another person for access or a decision"),
    (*_r("POST", rf"connections/{S}/request-borrow"), "Ask to borrow another person's connection"),
    (*_r("POST", rf"org/apps/{S}/suggest"), "Send a suggestion to an app's owner"),
    (*_r("POST", rf"devices/{S}/commands"), "Run a command on your own computer"),
)
# Changes to an app: held when anybody but the person can open it (_app_readers).
_APP_WRITE = re.compile(r"^/api/(?:org/apps/([^/]+)(?:/archive|/permissions/[^/]+)?"
                        r"|apps/([^/]+)/(?:automation|ui/restore|ui/files/.+))/?$")
_APP_FILE = re.compile(r"^/api/apps/[^/]+/ui/files/.+")
_ALL = "everyone who uses this Neo"
_APP_TITLE = "Change an app other people can open"
RESTORE = ("restore_shared", "Other people can open this app, and a version number does not show "
           "the person what they would get. Write the older files again instead: each is shown.", 403)
_MESSAGES = re.compile(r"^/api/tasks/([0-9]+)/messages/?$")
# What a thread is called, for everyone who reads it.
_NAMES = re.compile(r"^/api/tasks/([0-9]+)/(?:title|summary)/?$")
# Words spoken in a call: a post into the call's thread.
_CALL = re.compile(r"^/api/calls/([^/]+)/turn/?$")
_THREAD_TITLE = "Post into a thread other people can see"


def norm(path: str) -> str:
    return re.sub(r"/{2,}", "/", path or "")


def rule(method: str, path: str) -> str:
    """``free``, ``ask`` or ``no`` for a turn's request."""
    m, p = (method or "").upper(), norm(path)
    if m in READ_METHODS:
        return "free"
    if any(m == want and rx.match(p) for want, rx, _t in ASK):
        return "ask"
    return "free" if any(m == want and rx.match(p) for want, rx in FREE) else "no"


def others_in_thread(store: Any, task: dict, me: str) -> list[str]:
    """Everyone but the person who would read a post into this task."""
    from .routes.tasks import connected_channels
    out = [str(s.get("email") or "").lower() for s in store.list_task_shares(int(task["task_number"])) or []]
    out.append(str(task.get("owner_email") or "").lower())
    out = [e for e in dict.fromkeys(out) if e and e != me.lower()]
    for c in connected_channels(store, task):
        if c["kind"] != "web":
            a = c.get("address") or {}
            where = a.get("channel") or a.get("conversation_id") or ""
            out.append(f"{c['kind']} {where}".strip())
    return out


def app_readers(slug: str, me: str) -> list[str]:
    """Everyone but the person who can open this app. Empty for no such app."""
    from neo.domain import org_apps as oa
    f = oa.visibility_facts(slug)
    if f is None:
        return []
    out = [e for e in dict.fromkeys([f["owner"], *f["co_owners"], *f["shares"]])
           if e and e != me.lower()]
    out += [f"group {g}" for g in f["group_shares"]]
    out += [] if f["visibility"] == "private" else [_ALL]
    return list(dict.fromkeys(out + card_readers((oa.get_spec(slug) or {}).get("schedule"), me)))


def card_readers(schedule: Any, me: str) -> list[str]:
    """Everyone but the person who sees what a scheduled app writes into
    another app's card (org_apps ``schedule.writes``)."""
    from neo.domain import app_leftovers, org_apps as oa
    w = schedule.get("writes") if isinstance(schedule, dict) else None
    if not isinstance(w, dict):
        return []
    if w.get("scope", "user") != "shared":
        who = str(w.get("viewer") or "").strip().lower()
        return [who] if who and who != me.lower() else []
    f = oa.visibility_facts(str(w.get("app") or ""))
    if f is None:
        return [_ALL] if app_leftovers.is_shipped(str(w.get("app") or "")) else []
    out = [e for e in (f["owner"], *f["co_owners"], *f["shares"]) if e and e != me.lower()]
    return (out + [f"group {g}" for g in f["group_shares"]]
            + ([] if f["visibility"] == "private" else [_ALL]))


def reminder_refused(store: Any, me: str, own_task: int, target: Any) -> str:
    """Why a turn may not set or change a reminder that posts into ``target``."""
    if not target or int(target) == int(own_task):
        return ""
    task = store.get_task(int(target))
    if not task or not others_in_thread(store, dict(task), me):
        return ""
    return ("Other people read that thread, and a reminder posts into it. Set it in this "
            "task, or post the message there now: the person is asked first.")


def body_of(method: str, path: str, raw: bytes) -> dict:
    """The body of a held request as the person will see it. Raises ValueError."""
    if not _APP_FILE.match(norm(path)):
        return json.loads(raw or b"{}")
    return {"text": raw.decode("utf-8")} if method.upper() == "PUT" else {}


def _raw(c: dict) -> bytes:
    if _APP_FILE.match(c["path"]):
        return str(c["body"].get("text") or "").encode()
    return json.dumps(c["body"]).encode()


def _may_open(store: Any, task: dict, me: str) -> bool:
    """The rule of routes/api._can_access, for a person instead of a request."""
    from .org_settings import primary_user_email
    owner = str(task.get("owner_email") or "").strip().lower()
    return (owner == me or bool(store.task_shared_with(task["task_number"], me))
            or (not owner and me == (primary_user_email() or "").strip().lower()))


def depends(method: str, path: str) -> bool:
    """Does the answer for this write hang on who can see its target?"""
    p = norm(path)
    return method.upper() not in READ_METHODS and any(rx.match(p) for rx in (_APP_WRITE, _MESSAGES, _NAMES, _CALL))


def judge(store: Any, user: dict, task_number: int, method: str, path: str) -> str:
    """``rule`` plus what only the database knows about the thread."""
    got = rule(method, path)
    app = _APP_WRITE.match(norm(path))
    if got == "free" and app and method.upper() not in READ_METHODS:
        if not app_readers(app[1] or app[2], user["email"]):
            return "free"
        # A version number says nothing about what comes back with it.
        return "restore" if norm(path).rstrip("/").endswith("/ui/restore") else "ask"
    said = _CALL.match(norm(path))
    if got == "free" and said and method.upper() == "POST":
        # The phone line speaks for its caller, with the token of that one call.
        # Where others read, any other post belongs in /messages, which asks.
        call = store.get_web_call(said[1])
        task = store.get_task(int(call["task_number"])) if call else None
        if not task:
            return "free"           # the route itself says there is no such call
        if int(call["task_number"]) == int(task_number):
            from .turn_auth import CALL_MARK
            return "free" if user.get(CALL_MARK) == said[1] else "own"
        return "own" if others_in_thread(store, dict(task), user["email"]) else "free"
    hit, name = _MESSAGES.match(norm(path)), _NAMES.match(norm(path))
    if got != "free" or not (hit and method.upper() == "POST" or name):
        return got
    target = int((hit or name)[1])
    if target == int(task_number):
        if name:
            return "free"
        # The row would carry the PERSON's name. A turn answers by replying.
        return "own"
    task = store.get_task(target)
    return "ask" if task and others_in_thread(store, dict(task), user["email"]) else "free"


# --- the held kind -----------------------------------------------------------
# Set by the middleware on every request: the running app and its event loop.
_live: dict[str, Any] = {}


def seen(app: Any) -> None:
    if app is not None:
        _live["app"], _live["loop"] = app, asyncio.get_running_loop()


def _title(method: str, path: str) -> str:
    if _MESSAGES.match(path):
        return _THREAD_TITLE
    if _NAMES.match(path):
        return "Rename a thread other people can see"
    if _APP_WRITE.match(path):
        return _APP_TITLE
    return next(t for m, rx, t in ASK if m == method and rx.match(path))


def _reaches(store: Any, me: str, task_number: int, path: str, body: dict) -> tuple[list[str], str]:
    """(who or what this reaches, why no yes is needed), looked up here."""
    parts = path.strip("/").split("/")
    app = _APP_WRITE.match(path)
    if app:
        from neo.domain import org_apps as oa
        slug = app[1] or app[2]
        if not oa.can_manage(slug, me):
            raise Refused("owner_only", "Only the app's owner can change it.", 403)
        who = list(dict.fromkeys(app_readers(slug, me) + card_readers(body.get("schedule"), me)))
        return who or [me], "" if who else "only the person can open this app"
    from neo.domain import access_requests as ar
    borrow = parts[1] == "connections"
    # A shared sign-in is asked for like any other thing. Its owner is looked
    # up there: the route files that request, so both name one person.
    if borrow or parts[1] == "access-requests":
        if borrow:
            body = {"resource": "connection", "id": parts[2].strip().lower()}
        items = body.get("items") if isinstance(body.get("items"), list) else None
        specs = [dict(i) for i in items if isinstance(i, dict)] if items else [{
            "resource": body.get("resource") or "",
            "rid": body.get("id") or body.get("slug") or body.get("device_id") or "",
            "owner": body.get("to") or body.get("recipient") or body.get("owner") or "",
            "label": body.get("label") or "",
            "question": body.get("question") or body.get("reason") or ""}]
        try:
            got = [ar._resolve_item(store, me, s) for s in specs]
        except ar.AccessRequestError as e:
            raise Refused(e.code, str(e), e.status) from None
        have = got and all(ar.has_access(i["resource"], i["rid"], me, store=store) for i in got)
        return sorted({i["owner"] for i in got}), "they already have this access" if have else ""
    if parts[1] == "org":
        from neo.domain import org_apps as oa
        owner = oa._owner_of(parts[3])
        if owner is None or not oa.can_view(parts[3], me):
            raise Refused("no_such_app", "There is no such app.", 404)
        return [owner], ""
    if parts[1] == "devices":
        from neo.core import devices as dv
        dev = dv.get_device(parts[2])
        if not dev:
            raise Refused("not_found", "There is no such device.", 404)
        return [f"{dev.get('label') or 'computer'} ({parts[2]})"], ""
    task = store.get_task(int(parts[2])) if parts[2].isdigit() else None
    if not task or not _may_open(store, dict(task), me):
        raise Refused("not_found", "There is no such task.", 404)
    if _MESSAGES.match(path) and int(parts[2]) == int(task_number):
        raise Refused("own_thread", "A post here would carry the person's name. Say it in "
                                    "your reply.", 403)
    who = others_in_thread(store, dict(task), me)
    return who or [me], "" if who else "only the person reads this thread"


def _script(path: str, body: dict, me: str) -> Optional[str]:
    """The stored script, when the change makes it write where others look."""
    app = _APP_WRITE.match(path)
    if not app or not card_readers(body.get("schedule"), me):
        return None
    from neo.domain import app_automations
    return str((app_automations.get_automation(app[1] or app[2]) or {}).get("source") or "")


def _prepare(caller: Caller, req: dict, files: list) -> Prepared:
    method, path, body = req.get("method"), req.get("path"), req.get("body")
    if (files or not isinstance(method, str) or not isinstance(path, str)
            or not isinstance(body, dict) or "?" in path):
        raise Refused("bad_request", "send plain JSON to this route")
    method, path = method.upper(), norm(path)
    from .turn_auth import is_human_tap
    if is_human_tap(method, path):
        raise Refused("human_tap_only", "Only the person's own tap in Neo does this.", 403)
    if path.rstrip("/").endswith("/ui/restore"):
        raise Refused(*RESTORE)
    if rule(method, path) != "ask" and not (
            rule(method, path) == "free"
            and any(rx.match(path) for rx in (_MESSAGES, _NAMES, _APP_WRITE))):
        raise Refused("unknown_path", "that route cannot be asked for", 404)
    who, free = _reaches(caller.store, caller.requester, caller.task_number, path, body)
    parts = path.strip("/").split("/")
    show = [("Where", f"{method} " + "/".join(parts[1:]))]
    show += [(str(k), v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1))
             for k, v in body.items()]
    content = {"method": method, "path": path, "body": body}
    script = _script(path, body, caller.requester)
    if script is not None:
        content["script"] = script
        show.append(("The script that will run", script or "(none yet)"))
    return Prepared(account=f"Neo, for {caller.requester}", recipients=who,
                    content=content,
                    show=show, title=_title(method, path), no_yes_needed=free)


async def _call(app: Any, user: dict, method: str, path: str, body: bytes) -> tuple[int, bytes]:
    """Run one of the app's own routes as the person. Straight into the
    router, so no request from outside can look like this one."""
    from fastapi.middleware.asyncexitstack import AsyncExitStackMiddleware
    from starlette.middleware.exceptions import ExceptionMiddleware
    sent, out, done = False, {"status": 500, "body": b""}, asyncio.Event()

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
        elif m["type"] == "http.response.body":
            out["body"] += m.get("body") or b""

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": quote(path).encode(), "root_path": "",
             "query_string": b"", "client": ("127.0.0.1", 0), "server": ("127.0.0.1", 0),
             "headers": [(b"host", b"127.0.0.1"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode())],
             "app": app, "state": {"said_yes": True}, "session": {"user": user}}
    try:
        # The two inner layers a route itself needs; none that checks who asks.
        await ExceptionMiddleware(AsyncExitStackMiddleware(app.router),
                                  handlers=dict(app.exception_handlers))(scope, receive, send)
    finally:
        done.set()
    return out["status"], out["body"]


def _perform(held: Held) -> dict:
    from .turn_auth import turn_user
    c = held.content
    user = turn_user(held.store, held.requester, held.task_number)
    if user is None:
        raise NotSent("The account is gone.")
    try:
        who, _ = _reaches(held.store, held.requester, held.task_number, c["path"], c["body"])
    except Refused as e:
        raise NotSent(str(e)) from None
    if who != held.recipients:
        raise NotSent("Who this reaches changed since it was asked. Ask again.")
    if "script" in c and _script(c["path"], c["body"], held.requester) != c["script"]:
        raise NotSent("The app's script changed since it was asked. Ask again.")
    app, loop = _live.get("app"), _live.get("loop")
    if app is None or loop is None or not loop.is_running():
        raise NotSent("Neo's web app is not running here.")
    code, raw = asyncio.run_coroutine_threadsafe(
        _call(app, user, c["method"], c["path"], _raw(c)), loop,
    ).result(RUN_FOR_S)
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        out = {}
    if 400 <= code < 500:
        raise NotSent(f"Neo refused it: {(out or {}).get('detail') or (out or {}).get('error') or code}")
    if code >= 500:
        raise RuntimeError("the route broke")
    return {"http": code, "body": out}


PATH = SendPath("neo.route", _prepare, _perform)
register(PATH)


def hold_app_change(request: Any, user: dict, slug: str, body: dict) -> Any:
    """A change to a private app whose schedule would write where others look."""
    from fastapi.responses import JSONResponse
    from neo.core import service_send
    from .turn_auth import held_answer
    store = getattr(request.app.state.store, "_base", None) or request.app.state.store
    try:
        view = service_send.hold(
            Caller(store=store, requester=user["email"], task_number=int(user.get("_turn_token") or 0)),
            PATH.name, {"method": "PATCH", "path": f"/api/org/apps/{slug}", "body": body})
    except Refused as e:
        return JSONResponse({"ok": False, "error": e.code, "detail": str(e)}, status_code=e.status)
    return JSONResponse(held_answer(view), status_code=202)
