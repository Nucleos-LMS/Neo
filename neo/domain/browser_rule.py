"""When a turn may click and type in a signed-in browser.

A browser signed in to a mail, chat or social site can send as the person. Neo
cannot tell from a click whether it sends, so on those sites a turn may open,
read, scroll and take pictures, but every click, key and typed word needs the
person's yes for that site, in that task, for ``MINUTES`` minutes. That yes does
not show the words that will be sent, and the question says so.

Two held requests (``neo/core/service_send.py``), nothing of their own:

* ``browser.control``: a turn's own hand (``neo pane``, the pilot, the home VM);
* ``browser.app``: an app script that drives the person's own browser. A script
  cannot be judged step by step, so the yes is for its exact text.

Neo's own pages and its apps' pages are never for a turn's hand: the person is
signed in there, and a click could be the very yes a turn is waiting for.

A site that is not on the list is not judged. ``NEO_SEND_SITES`` (comma
separated host names) adds to it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import weakref
from contextlib import asynccontextmanager
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

from neo.core.service_send import Caller, Prepared, Refused, SendPath, hold, register

CONTROL, APP = "browser.control", "browser.app"
MINUTES = 15
APP_DAYS = 90
HOME_VM = "home-vm"
SELF = "neo-itself"
SELF_NO = ("This is Neo's own page, where the person says yes and no. A turn may read it, never click "
           "or type on it, or in a tab that was on it. Open a new tab for another site.")
ACTING = frozenset({"click", "type", "key", "download"})
VM_FREE = frozenset({"screenshot", "goto", "scroll", "move", "wait", "status"})

# Host names, each with everything below it. Sign-in hosts (accounts.google.com,
# login.microsoftonline.com) are left out on purpose: nothing is sent there.
SITES = frozenset("""
mail.google.com chat.google.com calendar.google.com docs.google.com drive.google.com
groups.google.com meet.google.com voice.google.com messages.google.com contacts.google.com
business.google.com sites.google.com classroom.google.com
outlook.com outlook.live.com outlook.office.com outlook.office365.com outlook.cloud.microsoft
teams.microsoft.com teams.live.com teams.cloud.microsoft office.com office365.com
cloud.microsoft sharepoint.com onedrive.live.com yammer.com
mail.yahoo.com mail.aol.com mail.proton.me proton.me fastmail.com zoho.com icloud.com hey.com
superhuman.com missiveapp.com frontapp.com gmx.com gmx.net mail.com tutanota.com tuta.com
slack.com discord.com discordapp.com telegram.org web.telegram.org whatsapp.com messenger.com
signal.org zoom.us webex.com intercom.com intercom.io
facebook.com instagram.com threads.net threads.com twitter.com x.com linkedin.com reddit.com
tiktok.com youtube.com pinterest.com tumblr.com snapchat.com bsky.app mastodon.social
nextdoor.com quora.com medium.com substack.com wordpress.com blogger.com ycombinator.com
producthunt.com buffer.com hootsuite.com sproutsocial.com later.com meetup.com eventbrite.com
craigslist.org wellfound.com indeed.com glassdoor.com einpresswire.com prnewswire.com
businesswire.com
github.com gitlab.com bitbucket.org atlassian.net atlassian.com trello.com asana.com
monday.com clickup.com linear.app notion.so notion.site airtable.com basecamp.com figma.com
miro.com dropbox.com box.com wetransfer.com docusign.com docusign.net hellosign.com
dropboxsign.com pandadoc.com hubspot.com salesforce.com force.com zendesk.com freshdesk.com
mailchimp.com sendgrid.com mailgun.com twilio.com constantcontact.com klaviyo.com
calendly.com typeform.com surveymonkey.com stackoverflow.com npmjs.com pypi.org
graph.microsoft.com graph.microsoft.us dod-graph.microsoft.us microsoftgraph.chinacloudapi.cn
www.googleapis.com gmail.googleapis.com chat.googleapis.com calendar-json.googleapis.com
docs.googleapis.com sheets.googleapis.com slides.googleapis.com people.googleapis.com
resend.com postmarkapp.com mandrillapp.com brevo.com sendinblue.com mailjet.com sparkpost.com
vonage.com nexmo.com messagebird.com bird.com plivo.com pushover.net ntfy.sh
zapier.com ifttt.com make.com n8n.cloud pipedream.com pipedream.net
""".split())
# A company's own webmail or chat has no fixed address; its first label gives it away.
_FIRST = frozenset({"mail", "webmail", "email", "owa", "outlook", "roundcube", "mattermost",
                    "rocketchat", "rocket", "chat", "slack", "teams", "zulip", "mastodon"})


def _extra() -> set[str]:
    from neo.core.config import setting
    return {h.strip().lower().strip(".") for h in (setting("SEND_SITES") or "").split(",") if h.strip()}


def _bare(url: Any) -> str:
    u = str(url or "").strip()
    while u.lower().startswith(("blob:", "filesystem:", "view-source:")):
        u = u.split(":", 1)[1]
    return u


def _host(url: Any) -> str:
    u = _bare(url)
    try:
        h = unquote(urlsplit(u).hostname or "").strip(".").lower()
        return h.encode("idna").decode() if h else ""
    except UnicodeError:
        return h
    except ValueError:
        return ""


def _is_neo(url: Any, h: str) -> bool:
    """Is this an address of Neo itself, or of an app's page?"""
    import os
    from neo.core import public_urls
    from neo.core.config import setting
    own = {public_urls.host(), public_urls.feed_host(), *public_urls.legacy_hosts()}
    own |= {_host(u if "://" in u else f"https://{u}") for u in (
        os.environ.get("VULCAN_PUBLIC_URL") or "", setting("PUBLIC_BASE") or "", setting("BASE_URL") or "")}
    if h in own - {""}:
        return True
    end = public_urls.apps_host_template().strip().lower().rpartition("{slug}")[2]
    if "." in end and h.endswith(end):
        return True
    if h == "localhost" or h.endswith(".localhost") or re.fullmatch(r"127\.[0-9.]+|0\.0\.0\.0|::1|::", h) \
            or h.startswith("::ffff:"):
        try:
            return urlsplit(_bare(url)).port in {8443, int(os.environ.get("VULCAN_PORT") or 8443)}
        except ValueError:
            return True
    return False


def site(url: Any) -> str | None:
    """The send site ``url`` is on, by the name the yes is given for, or None.
    ``SELF`` for Neo's own pages, which no yes opens."""
    h = _host(url)
    if h and _is_neo(url, h):
        return SELF
    if not h or "." not in h:
        return None
    known = SITES | _extra()
    parts = h.split(".")
    for i in range(len(parts) - 1):
        name = ".".join(parts[i:])
        if name in known:
            return name
    if parts[0] in _FIRST and len(parts) > 2:
        return h
    return None


def sites(urls: Iterable[Any]) -> list[str]:
    return sorted({s for s in map(site, urls) if s})


def _say(name: str) -> str:
    return "the browser in your home VM (every site in it)" if name == HOME_VM else name


def _vm_warning(who: str) -> str:
    return (" Neo cannot tell which page is open there: if that computer is signed in to Neo "
            f"itself, this also lets {who} answer questions like this one for you. Say no "
            "until you have signed out of Neo there.")


def _prepare_control(caller: Caller, request: dict, files) -> Prepared:
    name = str(request.get("site") or "").strip().lower()
    if name != HOME_VM:
        name = site(f"https://{name}/") or ""
    if name == SELF:
        raise Refused("neo_itself", SELF_NO, 403)
    if not name:
        raise Refused("not_a_send_site", "That site needs no yes.")
    if not int(caller.task_number or 0):
        raise Refused("no_task", "This only works inside a task.")
    return Prepared(
        account=caller.requester, recipients=[f"anyone reachable from {_say(name)}"],
        content={"site": name, "minutes": MINUTES},
        title=f"Let Neo click and type on {_say(name)}",
        show=[["What this allows",
               f"For {MINUTES} minutes, in this task only, Neo may click and type on {_say(name)}, "
               "signed in as you. It could send, post, change or delete there."
               + (_vm_warning("the turn") if name == HOME_VM else "")],
              ["What you will not see", "The exact words are not shown here first. "
               "Watch the browser pane, or say no and do this step yourself."]])


def _perform_control(held) -> dict:
    return {"allowed": held.content["site"], "minutes": held.content["minutes"]}


def _script_id(source: Any) -> str:
    return hashlib.sha256(str(source or "").encode("utf-8", "surrogatepass")).hexdigest()


def _record(slug: str, person: str) -> tuple[dict, dict]:
    """The record and script this person gets, pinned release included."""
    from neo.domain import app_pins
    try:
        spec, auto, _pin = app_pins.effective(slug, person)
    except app_pins.PinBroken as e:
        raise Refused("pinned_version", str(e), 409) from None
    return spec or {}, auto or {}


def app_sites(spec: dict, source: str) -> list[str]:
    """The send sites an app's record or script names."""
    named = [spec.get(k) for k in ("login_url", "warm_url", "api_base_url")]
    named += [f"https://{str(d).lstrip('*.')}/" for d in spec.get("egress_domains") or []]
    low = str(source or "").lower()
    said = {s for s in SITES | _extra()
            if s in low and re.search(rf"(?<![a-z0-9-]){re.escape(s)}(?![a-z0-9-])", low)}
    return sorted((set(sites(named)) | said) - {SELF})


def _app_content(slug: str, spec: dict, auto: dict, entry: Any, params: Any,
                 files: Any, *, exact: bool) -> dict:
    """What a yes for an app covers. ``exact``: also what this run hands to it,
    because on a send site those words can be what goes out."""
    src = str(auto.get("source") or "")
    out = {"app": slug, "script": _script_id(src), "exact": exact}
    if exact:
        out.update(entry=str(entry or "run"), params=json.loads(json.dumps(params or {}, default=str)),
                   files=[[str(n), str(h)] for n, h in files or []])
    return out


def _file_id(path: Any) -> list[str]:
    """Name and hash. Only for files the service was handed, never a path a turn names
    in a request for a yes."""
    try:
        with open(str(path), "rb") as f:
            return [str(path).rsplit("/", 1)[-1], hashlib.file_digest(f, "sha256").hexdigest()]
    except OSError:
        raise Refused("file_unreadable", "A file for this app could not be read.") from None


def _prepare_app(caller: Caller, request: dict, files) -> Prepared:
    slug = str(request.get("app") or "").strip()
    from neo.domain import org_apps
    if not org_apps.can_view(slug, caller.requester):
        raise Refused("no_such_app", "There is no such app with a script.", 404)
    spec, auto = _record(slug, caller.requester)
    src = str(auto.get("source") or "")
    if not src:
        raise Refused("no_such_app", "There is no such app with a script.", 404)
    if not int(caller.task_number or 0):
        raise Refused("no_task", "This only works inside a task.")
    in_vm = "home_vm" in org_apps.declared_permissions(slug, spec)
    named = app_sites(spec, src)
    exact = bool(named) or bool(request.get("exact"))
    content = _app_content(slug, spec, auto, request.get("entry"), request.get("params"),
                           request.get("files"), exact=exact)
    show = [["What this allows",
             f"The app '{slug}' runs the script below in your own browser, signed in as you. "
             f"The yes holds for {APP_DAYS} days and ends when the script changes."
             + ("" if exact else " It also covers whatever a task gives the script: words to look for, "
                "dates, files. Say no if the script passes such words on to a place you do not expect.")
             + (" It may also click and type on the whole screen of your home VM."
                + _vm_warning("the app") if in_vm else "")]]
    if named:
        show.append(["Sites where it could send as you", ", ".join(named)])
    if exact:
        show.append(["What it is given", json.dumps(
            {k: content[k] for k in ("entry", "params", "files")}, indent=1, ensure_ascii=False)])
    show.append(["Script", src])
    return Prepared(account=caller.requester,
                    recipients=[f"anyone the app '{slug}' can reach from your browser"],
                    content=content, show=show, title=f"Let the app '{slug}' use your browser")


def _perform_app(held) -> dict:
    return {"allowed": held.content["app"]}


register(SendPath(CONTROL, _prepare_control, _perform_control))
register(SendPath(APP, _prepare_app, _perform_app))


def _said_yes(caller: Caller, path: str, content: dict, for_s: int, *, any_task: bool) -> bool:
    """Is there a yes of this person's, for exactly ``content``, still in time?"""
    now = int(time.time())
    q = ("SELECT frozen FROM held_sends WHERE path = ? AND requester = ? AND status = 'sent' "
         "AND no_yes = 0 AND decided_at > ? AND decided_at <= ?")
    args: list = [path, caller.requester, now - for_s, now + 5]
    if not any_task:
        q += " AND task_number = ?"
        args.append(int(caller.task_number))
    with caller.store._conn() as c:
        rows = c.execute(q, args).fetchall()
    return any(json.loads(r[0]).get("content") == content for r in rows)


def _asked(view: dict, what: str) -> dict:
    return {"ok": False, "error": "needs_yes", "held": view.get("id"), "status": view.get("status"),
            "msg": f"{what} Neo asked the person in this task. Nothing was clicked or typed. "
                   "Stop here; go on after their yes, then repeat the step."}


def _no(code: str, msg: str) -> dict:
    return {"ok": False, "error": code, "msg": msg}


def may_act(store: Any, requester: str | None, task: Any, names: Iterable[str]) -> dict | None:
    """None when a turn may click and type on every site in ``names``; else what
    to answer it. Asks for the first site without a yes. Any fault is a no."""
    names = list(names)
    if not names:
        return None
    if SELF in names:
        return _no("neo_itself", SELF_NO)
    try:
        caller = Caller(getattr(store, "_base", None) or store, (requester or "").strip().lower(),
                        int(task or 0))
        for name in names:
            if not _said_yes(caller, CONTROL, {"site": name, "minutes": MINUTES},
                             MINUTES * 60, any_task=False):
                return _asked(hold(caller, CONTROL, {"site": name}),
                              f"Clicking and typing on {_say(name)} needs a yes.")
        return None
    except Refused as e:
        return _no(e.code, f"Clicking and typing on {names[0]} needs a yes, and Neo could not ask: {e}")
    except Exception as e:  # noqa: BLE001 - what cannot be checked is not allowed
        return _no("needs_yes", f"Neo could not check for a yes ({type(e).__name__}).")


def app_may_run(store: Any, requester: str | None, task: Any, slug: str, spec: dict, auto: dict,
                *, entry: Any = None, params: Any = None, files: Any = None,
                exact: bool = False) -> str | None:
    """None when this app script may drive the person's own browser, else why not."""
    try:
        caller = Caller(getattr(store, "_base", None) or store, (requester or "").strip().lower(),
                        int(task or 0))
        exact = exact or bool(app_sites(spec, str(auto.get("source") or "")))
        files = [_file_id(f) for f in files or []]
        want = _app_content(slug, spec, auto, entry, params, files, exact=exact)
        if _said_yes(caller, APP, want, APP_DAYS * 86400, any_task=True):
            return None
        hold(caller, APP, {"app": slug, "entry": entry, "params": params, "files": files,
                           "exact": exact})
        return (f"'{slug}' runs a script in the person's own browser, which needs their yes for "
                "this script. Neo asked them in this task. Run it again after the yes.")
    except Refused as e:
        return f"'{slug}' needs the person's yes to use their browser, and Neo could not ask: {e}"
    except Exception as e:  # noqa: BLE001
        return f"'{slug}' needs the person's yes to use their browser; the check failed ({type(e).__name__})."


async def page_urls(page: Any, cdp: Any = None) -> list[str]:
    """Every address a click or key on ``page`` could land on: the page, each frame
    a person could see, and the pages it can be sent back to at once."""
    out = [page.url]
    for f in page.frames:
        if f is page.main_frame or not site(f.url):
            continue
        try:
            box = await (await f.frame_element()).bounding_box()
        except Exception:  # noqa: BLE001 - not measurable: count it
            box = {"width": 99, "height": 99}
        if box and box["width"] > 4 and box["height"] > 4:
            out.append(f.url)
    if cdp is not None:
        hist = await cdp.send("Page.getNavigationHistory")
        out += [e.get("url") for e in hist.get("entries") or []]
    return out


class PageMoving(Exception):
    """The page is on its way to another address, so nobody can say where a key would land."""


#: Per page: the requests for a new page that have not arrived yet.
_COMING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_LAND_S = 10.0
_MOVING = ("The page is still loading another address. Nothing was clicked or typed. "
           "Wait for it, or stop it, then repeat the step.")


def watch(page: Any) -> bool:
    """Keep track of where ``page`` is going. False the first time: what was
    already on its way then is not known."""
    if page in _COMING:
        return True
    coming = _COMING[page] = set()
    answered = weakref.WeakSet()

    def begins(req):
        if not req.is_navigation_request():
            return
        try:
            top = req.frame == page.main_frame
        except Exception:  # noqa: BLE001 - its frame is not there yet: a new page's own
            top = True
        if top or site(req.url):
            coming.add(req)

    def there(req, frame=None):
        """It arrived: answered by a page, not by another address, and its own
        frame shows it. (Another frame, or a page that only writes the same
        address over itself, proves nothing.)"""
        try:
            return (req in answered and (frame is None or req.frame == frame)
                    and req.frame.url.split("#")[0] == req.url.split("#")[0])
        except Exception:  # noqa: BLE001 - its frame is not there yet
            return False

    def answers(resp):
        if resp.request in coming and not 300 <= resp.status < 400:
            answered.add(resp.request)
            if there(resp.request):
                coming.discard(resp.request)

    def lands(frame):
        coming.difference_update([q for q in coming if there(q, frame)])

    page.on("request", begins)
    page.on("response", answers)
    page.on("requestfinished", coming.discard)
    page.on("requestfailed", coming.discard)
    page.on("framenavigated", lands)
    return False


def _from(req: Any, before: set) -> bool:
    """One of ``before``, or where one of them was sent on to."""
    while req is not None and req not in before:
        req = req.redirected_from
    return req is not None


async def _tell(cdp: Any, what: str, *args: Any) -> None:
    """Tell the browser something. For a moment, while one page takes over from
    another, there is no page to tell: then again."""
    end = time.monotonic() + _LAND_S
    while True:
        try:
            await cdp.send(what, *args)
            return
        except Exception as e:  # noqa: BLE001
            if "Not attached to an active page" not in str(e):
                raise
            if time.monotonic() > end:
                raise PageMoving(_MOVING) from e
        await asyncio.sleep(0.05)


@asynccontextmanager
async def held_still(page: Any, cdp: Any, on: bool = True):
    """Inside, ``page`` goes to no other address: ask where it is, get the yes,
    then press. A key or a click at a place goes to whatever page is there when it
    arrives, and a page can send itself to a mail site just after it was looked at.
    What the page or the click starts meanwhile goes on afterwards.
    ``on`` is false for a person's own hand, which is never held."""
    if not on:
        yield
        return
    known = watch(page)
    try:
        await _tell(cdp, "Fetch.enable", {"patterns": [
            {"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}]})
        if not known:
            await _tell(cdp, "Page.stopLoading")
        end = time.monotonic() + _LAND_S
        before, quiet = set(_COMING[page]), 0       # what starts from here on is held
        while quiet < 2:            # twice: a redirect ends one request, then begins the next
            if any(_from(q, before) for q in list(_COMING[page])):
                quiet = 0
                if time.monotonic() > end:
                    raise PageMoving(_MOVING)
                await asyncio.sleep(0.05)
            else:
                quiet += 1
                await _tell(cdp, "Page.getNavigationHistory")     # what was said before this is in
        yield
    finally:
        try:
            await asyncio.wait_for(cdp.send("Fetch.disable"), 5)
        except Exception:  # noqa: BLE001 - the tab is gone
            pass


async def aimed(page: Any, locator: Any, timeout: int = 8000) -> tuple[Any, list[str]]:
    """The one element a click is aimed at, and the addresses it belongs to. The
    element dies with its page, so a page swapped in after the check gets no click."""
    el = await locator.element_handle(timeout=timeout)
    fr = await el.owner_frame()
    return el, [page.url, fr.url if fr is not None else ""]
