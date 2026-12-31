"""Microsoft 365 for a turn: the service holds the tokens, the turn asks.

One general path, ``mail.graph``: read (nothing leaves, no question), own
drafts and own unshared files (no question, checked by a lookup), and every
other write (the person is asked about that exact request). ``neo/domain/
turn_http.py`` is the turn's side; the old client classes go through it.

``as`` says with which key: ``me`` (the person's own connection), ``admin`` and
``app`` (the organisation's; super admins, and never for reading another
person's mail, chats or files), ``neo`` (Neo's own mailbox; super admins).
"""
from __future__ import annotations

import json
import re
import urllib.parse
from contextlib import nullcontext
from typing import Any

from neo.core.env_guard import assert_can_send
from neo.core.service_send import (Caller, File, Held, NotSent, Prepared, ReadPath, Refused,
                                   SendPath, register, register_read)
from neo.domain import held_common as H

PROTOCOLS = ("microsoft_graph",)
READING_POSTS = ("findmeetingtimes", "getschedule", "getmailtips", "query")
HEADERS = {"accept": "Accept", "content-type": "Content-Type", "if-match": "If-Match",
           "prefer": "Prefer", "consistencylevel": "ConsistencyLevel"}

#: Never read out and never written: what these answer IS a key.
KEYS = {"authentication", "bitlocker", "informationprotection", "devicelocalcredentials", "secrets",
        "synchronization", "addpassword", "addkey", "addtokensigningcertificate"}
#: Writes that hand out rights or a signed address; no question makes them fit for a turn.
NEVER_WRITTEN = KEYS | {"applications", "serviceprincipals", "oauth2permissiongrants", "$batch",
                        "createuploadsession", "approleassignments", "approleassignedto"}
#: What ``admin`` and ``app`` may read about another person.
ABOUT_OTHERS = {"calendar", "calendars", "calendarview", "events", "licensedetails", "memberof",
                "transitivememberof", "manager", "directreports", "photo", "registereddevices",
                "owneddevices", "mailboxsettings"}
ORG_READS = {"users", "groups", "sites", "teams", "organization", "subscribedskus", "directoryroles",
             "auditlogs", "domains", "me", "devices", "directory", "reports", "contacts"}

DRAFT_KEYS = {"subject", "body", "toRecipients", "ccRecipients", "bccRecipients", "importance",
              "attachments"}
MARK_KEYS = {"isRead", "categories", "flag"}
ATTACHMENT_KEYS = {"@odata.type", "name", "contentBytes", "contentType", "isInline", "contentId"}
#: Set by the mail server, or a mark that leaves with nobody.
VOLATILE = {"changeKey", "lastModifiedDateTime", "isRead", "webLink", "parentFolderId", "flag",
            "categories", "bodyPreview", "inferenceClassification", "id", "createdDateTime",
            "receivedDateTime", "sentDateTime", "conversationId", "conversationIndex",
            "internetMessageId", "hasAttachments", "isDraft"}


# --- whose key ---------------------------------------------------------------

def _client(requester: str, req: dict) -> tuple[Any, str]:
    from neo.domain import ms_graph
    kind = str(req.get("as") or "me")
    person = str(req.get("person") or "").strip().lower()
    if person and not H.same_person(person, requester):
        raise Refused("not_yours", "a turn may only use its own person's account", 403)
    if kind == "me":
        own = H.pick_account(requester, PROTOCOLS, req.get("account"))
        return ms_graph.GraphClient(token_path=own.token_path), f"{own.label or requester} (Microsoft 365)"
    if kind not in ("admin", "app", "neo"):
        raise Refused("bad_call", "unknown account kind")
    if not H.is_super(requester):
        raise Refused("not_yours", "only a super admin may use the organisation's account", 403)
    if kind == "admin":
        return ms_graph.admin_client(), f"{ms_graph.admin_user() or 'the admin account'} (Microsoft 365 admin)"
    if kind == "app":
        return ms_graph.GraphAppOnlyClient(), "the organisation's app (Microsoft 365, may act for anyone)"
    from neo.domain import email_app
    c = email_app.AppOnlyGraphClient()
    return c, f"{c.mailbox} (Neo's own mailbox)"


def _call(client: Any, method: str, path: str, *, body: Any = None, data: bytes | None = None,
          headers: dict | None = None) -> tuple[int, bytes]:
    """One request. Only a read is tried again, with a fresh token."""
    def go() -> tuple[int, str, bytes]:
        h = {"Accept": "application/json", **(headers or {}),
             "Authorization": f"Bearer {client._access_token()}"}
        return client._http_request(method, f"{client.graph_base}/{path}", data=data,
                                    json_body=body, headers=h)
    status, _text, raw = go()
    if status == 401 and method == "GET":
        if hasattr(client, "_fetch_app_token"):
            client._fetch_app_token()
        else:
            client._refresh_token()
        status, _text, raw = go()
    return status, raw


def _get(client: Any, segs: list[str], pairs: list[tuple[str, str]] = ()) -> dict:
    status, raw = _call(client, "GET", H.write_address(segs, list(pairs)))
    if status != 200:
        raise Refused("unresolved", f"could not look this up first (HTTP {status})")
    out = json.loads(raw)
    return out if isinstance(out, dict) else {}


# --- the address -------------------------------------------------------------

def _shape(segs: list[str]) -> list[str]:
    """Lower-case parts to judge by: ``messages('x')`` is ``messages/x`` and
    ``applications(appId='x')`` is ``applications/appid='x'``."""
    out = []
    for s in segs:
        m = re.fullmatch(r"([A-Za-z.]+)\((.*)\)", s)
        for part in ([m[1], m[2].strip("'")] if m else [s]):
            if part or not m:
                out.append(re.sub(r"^microsoft\.graph\.", "", part.lower()))
    return out


def _split(segs: list[str]) -> tuple[list[str], list[str]]:
    """(Graph's own words and ids, names of folders and files) of an address.
    Names stand between two colons: ``root:/a/b:``, ``items/x:/a:``, ``sites/host:/sites/a:``."""
    words, names, inside = [], [], False
    for i, s in enumerate(segs):
        if inside:
            names.append(s)
            inside = not s.endswith(":")
            continue
        words.append(s)
        before = segs[i - 1].lower() if i else ""
        inside = s.endswith(":") and (s.lower() == "root:" or before in ("items", "sites"))
    return words, names


def _plain_ids(segs: list[str]) -> None:
    """A write names an id as its own part, so that it is looked up and shown.
    Only a workbook has addresses that need the other form."""
    for s in _split(segs)[0]:
        if s.lower() == "workbook":
            return
        if re.fullmatch(r"[A-Za-z.]+\(.*\)", s):
            raise Refused("bad_address", "write an id as its own part: messages/<id>, not messages('<id>')")


def _headers(raw: Any) -> dict:
    out = {}
    for k, v in (raw or {}).items() if isinstance(raw, dict) else ():
        name = HEADERS.get(str(k).lower())
        if name and isinstance(v, str) and len(v) < 500 and v.isprintable() and "redeem" not in v.lower():
            out[name] = v
    return out


def _clean(v: Any) -> Any:
    """Take signed addresses out of an answer: whoever holds one needs no key."""
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if not isinstance(v, dict):
        return v
    out = {k: _clean(x) for k, x in v.items()
           if not (k.lower().endswith("downloadurl") or k.lower() == "uploadurl")}
    if str(out.get("scope") or "").lower() == "anonymous" and "webUrl" in out:
        out["webUrl"] = "(link anyone can open; not shown to a turn)"
    return out


def _somebodys_files(shape: list[str], pairs: list[tuple[str, str]]) -> bool:
    """A OneDrive is a site of its own, and a list item leads to its file."""
    where = "/".join(shape)
    return ("driveitem" in where or any("driveitem" in v.lower() for _k, v in pairs)
            or "/personal/" in where or "-my.sharepoint" in where
            or (shape[0] == "sites" and len(shape) > 2 and shape[1] != "root" and "." not in shape[1]))


def _may_read(kind: str, client: Any, segs: list[str], shape: list[str], pairs: list[tuple[str, str]]) -> None:
    if KEYS & set(_shape(_split(segs)[0])):
        raise Refused("not_readable", "this holds keys and is not read for a turn", 403)
    if kind == "neo" and shape[:2] != ["users", client.mailbox.lower()]:
        raise Refused("not_yours", "only Neo's own mailbox", 403)
    if kind in ("admin", "app"):
        expands = {re.split(r"[(/]", p.strip().lower())[0] for k, v in pairs if k.lower() in ("$expand", "expand")
                   for p in v.split(",")}
        others = shape[0] in ("users", "me") and (
            set(shape[2 if shape[0] == "users" else 1:][:1]) | expands) - ABOUT_OTHERS
        if shape[0] not in ORG_READS or others or {
                "messages", "drive", "drives", "chats", "threads", "conversations", "onenote",
                "getallmessages"} & (set(shape) | expands) or _somebodys_files(shape, pairs):
            raise Refused("not_yours", "another person's mail, chats and files are not read for a turn", 403)


def read(caller: Caller, req: dict) -> dict:
    client, _acct = _client(caller.requester, req)
    segs, pairs = H.read_address(req.get("path"))
    shape, method = _shape(segs), str(req.get("method") or "GET").upper()
    _may_read(str(req.get("as") or "me"), client, segs, shape, pairs)
    files = shape[0] in ("drives", "sites", "shares") or (
        shape[1 if shape[0] == "me" else 2:][:1] in (["drive"], ["drives"]))
    if not files:
        H.no_slash_inside(segs)
        pairs = _with_subject(shape, pairs, segs[-1])
        chat = shape[1 if shape[0] == "me" else 2:][:1] == ["chats"]
        if method == "GET" and shape[0] in ("me", "users") and "messages" in shape and not chat and (
                {"filter", "search"} & {k.lower().lstrip("$") for k, _v in pairs}):
            if shape[-1] == "messages":
                return _searched(client, segs, pairs, _headers(req.get("headers")))
            if shape[-1] != "delta" and "attachments" not in shape:
                raise Refused("bad_address", "search or filter me/messages itself")
    body = None
    if method == "POST" and shape[-1] in READING_POSTS and (shape[-1] != "query" or shape == ["search", "query"]):
        if str(req.get("as") or "me") in ("admin", "app") and shape[0] == "search":
            raise Refused("not_yours", "only with the person's own account", 403)
        H.no_slash_inside(segs)
        body = req.get("json") if isinstance(req.get("json"), dict) else {}
        if shape[0] == "search":
            _no_mail_search(body)
    elif method != "GET":
        raise Refused("not_a_read", "this changes something: ask for it as a send", 403)
    status, raw = _call(client, method, H.write_address(segs, pairs), body=body,
                        headers=_headers(req.get("headers")))
    return H.answer(status, raw, _clean, mail=not files)


def _with_subject(shape: list[str], pairs: list[tuple[str, str]], last: str = "") -> list[tuple[str, str]]:
    """A search in the mail that hands back ids alone would still confirm a
    guessed piece of one of Neo's own codes, so every mail comes with its
    subject (``own_codes`` goes by it) and a search never comes as a count."""
    if shape[0] not in ("me", "users"):
        return pairs
    name = {k: k.lower().lstrip("$") for k, _v in pairs}
    if any(name[k] == "expand" and "messages" in v.lower() for k, v in pairs):
        raise Refused("bad_address", "read the messages by themselves, not as an expansion")
    if "messages" not in shape:
        return pairs
    if {"filter", "search"} & set(name.values()):
        if shape[-1] == "$count":
            raise Refused("bad_address", "list the messages; a search is not counted")
        pairs = [(k, v) for k, v in pairs if name[k] != "count"]
    if shape[-1] in ("messages", "delta") or last.lower().startswith("microsoft.graph."):
        pairs = [(k, ",".join([v, *(w for w in ("subject", "bodyPreview") if w.lower() not in
                                    [x.strip().lower() for x in v.split(",")])])) if name[k] == "select" else (k, v)
                 for k, v in pairs]
    return pairs


def _searched(client: Any, segs: list[str], pairs: list[tuple[str, str]], headers: dict) -> dict:
    """One page of a list of mails that is searched or filtered.

    Neo's own sign-in mails are left out, and a page that comes back one short
    would still confirm a guessed piece of a code. So the service reads from
    the start, as far as needed, and cuts the page after they are out."""
    from neo.domain import own_codes
    name = {k: k.lower().lstrip("$") for k, _v in pairs}
    if "skiptoken" in name.values():
        raise Refused("bad_address", "follow the next page's address as it was given")

    def number(what: str, usual: int) -> int:
        got = [v for k, v in pairs if name[k] == what]
        if len(got) > 1 or (got and not re.fullmatch(r"\d{1,5}", got[0])):
            raise Refused("bad_address", f"${what} must be one number")
        return int(got[0]) if got else usual
    top, skip = number("top", 10), number("skip", 0)
    if not 0 < top <= 1000:
        raise Refused("bad_address", "$top is 1 to 1000")
    rest = [(k, v) for k, v in pairs if name[k] not in ("top", "skip")]
    most = 1000 if "select" in name.values() else 200       # without it whole mails come
    ask, rows, end = [*rest, ("$top", str(min(skip + top + 50, most)))], [], skip + top
    # Graph ends a search at 1000 mails, so ours ends well before: one of Neo's
    # own mails among them must not make the list one shorter.
    ends = 900 if "search" in name.values() else None
    end = min(end, ends or end)
    for _ in range(60):
        status, raw = _call(client, "GET", H.write_address(segs, ask), headers=headers)
        if status != 200:
            return H.answer(status, raw, _clean, mail=True)
        got = own_codes.scrub(_clean(json.loads(raw)))
        rows += got.get("value") or []
        more = urllib.parse.urlsplit(str(got.get("@odata.nextLink") or "")).query
        if len(rows) > end or not more:
            break
        if len(rows) >= 40 * most:
            raise Refused("too_big", "too many mails for one search: narrow it")
        ask = urllib.parse.parse_qsl(more, keep_blank_values=True)
    else:
        raise Refused("too_big", "too many mails for one search: narrow it")
    out: dict = {"value": rows[skip:end]}
    if len(rows) > end and end == ends:
        out["note"] = f"a search ends at {ends} mails: narrow it to see others"
    elif len(rows) > end:
        out["@odata.nextLink"] = f"{client.graph_base}/" + H.write_address(
            segs, [*rest, ("$top", str(top)), ("$skip", str(end))])
    return H.answer(200, json.dumps(out).encode())


#: What the search over everything may look for. Mail has its own search.
SEARCHED = {"driveitem", "listitem", "list", "site", "drive", "event", "person", "chatmessage"}


def _no_mail_search(body: dict) -> None:
    asked = body.get("requests")
    for r in asked if isinstance(asked, list) and asked else [None]:
        kinds = r.get("entityTypes") if isinstance(r, dict) else None
        if not isinstance(kinds, list) or not kinds or any(str(k).lower() not in SEARCHED for k in kinds) \
                or any(k.lower() == "entitytypes" and k != "entityTypes" for k in r):
            raise Refused("bad_call", "search mail with me/messages?$search=...; here name entityTypes out of "
                                      + ", ".join(sorted(SEARCHED)))
    if any(k.lower() == "requests" and k != "requests" for k in body):
        raise Refused("bad_call", "write requests in its usual form")


# --- what needs no yes -------------------------------------------------------

def _after_folder(shape: list[str]) -> list[str]:
    """``me/mailfolders/x/messages/y`` -> ``messages/y`` (likewise calendars)."""
    rest = shape[1:] if shape[0] == "me" else shape[2:]
    while rest and rest[0] in ("mailfolders", "childfolders", "calendars", "calendargroups") and len(rest) > 2:
        rest = rest[2:]
    if rest[:1] == ["calendar"] and len(rest) > 1:
        rest = rest[1:]
    return rest


def _draft_body(body: Any) -> bool:
    return isinstance(body, dict) and set(body) <= DRAFT_KEYS and all(
        _plain_attachment(a) for a in body.get("attachments") or [])


def _plain_attachment(a: Any) -> bool:
    return (isinstance(a, dict) and set(a) <= ATTACHMENT_KEYS
            and a.get("@odata.type") == "#microsoft.graph.fileAttachment"
            and not a.get("isInline"))  # an inline file has no chip on the card


def _is_draft(client: Any, mid: str) -> bool:
    return _get(client, ["me", "messages", mid], [("$select", "id,isDraft")]).get("isDraft") is True


def _own_mail(client: Any, method: str, segs: list[str], shape: list[str], body: Any) -> str:
    rest = _after_folder(shape)
    if rest[:1] != ["messages"]:
        return ""
    raw_ids = [s for s in segs if s.lower() in rest[1:]]
    if len(rest) == 1:
        ok = method == "POST" and _draft_body(body) and shape in (
            ["me", "messages"], ["me", "mailfolders", "drafts", "messages"])
        return "a draft in the person's own mailbox" if ok else ""
    if segs[:2] != ["me", "messages"] or len(raw_ids) < 1 or not H.PLAIN_ID.fullmatch(segs[2]):
        return ""
    mid, what = segs[2], shape[3:]
    if method == "POST" and what in (["createreply"], ["createreplyall"], ["createforward"]):
        b = body or {}
        if set(b) <= {"comment", "message", "toRecipients"} and _draft_body(b.get("message") or {}):
            return "a draft in the person's own mailbox"
    elif method == "PATCH" and not what and isinstance(body, dict) and body:
        if set(body) <= MARK_KEYS:
            # The first time a mail is marked read, its sender may get a receipt.
            asks = body.get("isRead") and _get(client, ["me", "messages", mid], [
                ("$select", "id,isReadReceiptRequested")]).get("isReadReceiptRequested")
            return "" if asks else "a mark on the person's own mail"
        if set(body) <= DRAFT_KEYS | MARK_KEYS and "attachments" not in body and _is_draft(client, mid):
            return "a draft in the person's own mailbox"
    elif method == "DELETE" and (not what or (len(what) == 2 and what[0] == "attachments"
                                             and H.PLAIN_ID.fullmatch(segs[4]))):
        return "a draft in the person's own mailbox" if _is_draft(client, mid) else ""
    elif method == "POST" and what == ["attachments"] and _plain_attachment(body):
        return "a draft in the person's own mailbox" if _is_draft(client, mid) else ""
    elif method == "POST" and what == ["move"] and isinstance(body, dict):
        if set(body) == {"destinationId"} and body["destinationId"] in ("archive", "inbox"):
            return "a move inside the person's own mailbox"
    return ""


def _above(folder: list[str]) -> list[str]:
    """The folder above ``root:/a/b:``."""
    names = "/".join(folder)[len("root:/"):].rstrip(":").split("/")[:-1]
    return f"root:/{'/'.join(names)}:".split("/") if names else ["root"]


def _only_owner(client: Any, drive: str, item: list[str]) -> bool:
    """True when nobody but the drive's owner can open the item."""
    status, raw = _call(client, "GET", H.write_address(["drives", drive, *item, "permissions"], []))
    if status == 404 and item and item[0].lower() == "root:":
        # Not there yet: it will get the rights of the folder it is made in.
        return _only_owner(client, drive, _above(item))
    if status != 200:
        return False
    got = json.loads(raw)
    perms = got.get("value")
    return (isinstance(perms, list) and bool(perms) and not got.get("@odata.nextLink")
            and all(isinstance(p, dict) and p.get("roles") == ["owner"] and not p.get("link") for p in perms))


def _file_place(segs: list[str], shape: list[str], method: str):
    """(drive id or "", folder, item or None) of a plain upload or new folder,
    or None. ``folder`` and ``item`` are address parts below the drive."""
    if shape[:2] == ["me", "drive"]:
        drive, at, low = "", segs[2:], shape[2:]
    elif shape[:1] == ["drives"] and len(segs) > 3 and re.fullmatch(r"[A-Za-z0-9!_\-]+", segs[1]):
        drive, at, low = segs[1], segs[2:], shape[2:]
    else:
        return None
    ident = r"[A-Za-z0-9!_\-]+"
    if method == "POST" and low[-1:] == ["children"]:
        folder = at[:-1]
        whole = "/".join(folder)
        ok = whole.lower() == "root" or re.fullmatch(rf"items/{ident}", whole) or re.fullmatch(r"root:/[^:]+:", whole)
        return (drive, folder, None) if ok else None
    if method != "PUT" or low[-1:] != ["content"]:
        return None
    at = at[:-1]
    whole = "/".join(at)
    if re.fullmatch(rf"items/{ident}", whole):
        return drive, None, at
    m = re.fullmatch(rf"(root|items/{ident}):/([^:]+):", whole)
    if not m:
        return None
    above = m[2].split("/")[:-1]
    folder = (f"{m[1]}:/{'/'.join(above)}:" if above else m[1]).split("/")
    return drive, folder, at


def _own_file(client: Any, method: str, segs: list[str], shape: list[str], body: Any,
              pairs: list[tuple[str, str]]) -> str:
    place = _file_place(segs, shape, method)
    if place is None or pairs:
        return ""
    if method == "POST" and not (isinstance(body, dict) and set(body) <= {
            "name", "folder", "@microsoft.graph.conflictBehavior"} and body.get("folder") == {}):
        return ""
    drive, folder, item = place
    status, raw = _call(client, "GET", "me/drive?" + urllib.parse.urlencode({"$select": "id,driveType"}))
    mine = json.loads(raw).get("id") if status == 200 else None     # not everybody has a OneDrive
    if not mine or (drive and drive != mine):
        return ""
    if folder is not None and not _only_owner(client, mine, folder):
        return ""
    if item is not None:
        status, _raw = _call(client, "GET", H.write_address(["drives", mine, *item], []))
        if status != 404 and not (status == 200 and _only_owner(client, mine, item)):
            return ""
    return "the person's own file, open to nobody else"


def _own_chat(client: Any, shape: list[str], method: str, body: Any) -> str:
    """Opening the one-to-one chat with a colleague shows nobody anything
    until something is posted, and posting is asked about."""
    if method != "POST" or shape != ["chats"] or not isinstance(body, dict) \
            or set(body) != {"chatType", "members"} or body["chatType"] != "oneOnOne":
        return ""
    members = body["members"]
    if not isinstance(members, list) or len(members) != 2:
        return ""
    for m in members:
        if not isinstance(m, dict) or set(m) != {"@odata.type", "roles", "user@odata.bind"}:
            return ""
        got = re.fullmatch(re.escape(client.graph_base) + r"/users\('([0-9a-fA-F\-]{36})'\)", str(m["user@odata.bind"]))
        if not got:
            return ""
        who = _get(client, ["users", got[1]], [("$select", "id,userType")])
        if str(who.get("id")).lower() != got[1].lower() or str(who.get("userType") or "").lower() != "member":
            return ""
    return "an empty chat with a colleague"


# --- a draft that is to be sent ----------------------------------------------

def _draft_now(client: Any, base: list[str], mid: str) -> tuple[dict, list[File]]:
    """The draft as it is in the mailbox at this moment, whole."""
    d = _get(client, [*base, "messages", mid])
    if d.get("isDraft") is not True:
        raise Refused("unresolved", "that is not a draft (any more)")
    frozen = {k: v for k, v in d.items() if not k.startswith("@odata") and k not in VOLATILE and v not in (None, [], "", {})}
    files, listed = [], []
    rows: list = []
    while True:
        page = _get(client, [*base, "messages", mid, "attachments"], [("$top", "10"), ("$skip", str(len(rows)))])
        rows += page.get("value") or []
        if not page.get("@odata.nextLink") or not page.get("value"):
            break
        if len(rows) > 25:
            raise Refused("too_big", "too many attachments to show (25 at most)")
    for a in rows:
        a = {k: v for k, v in a.items() if k not in ("lastModifiedDateTime", "@odata.mediaContentType")}
        listed.append(H.lift_files(a, files))
    return {"message": frozen, "attachments": listed}, files


def _people(rows: Any) -> list[str]:
    out = []
    for r in rows or []:
        e = (r or {}).get("emailAddress") or {}
        if e.get("address"):
            name = str(e.get("name") or "")
            out.append(f"{name} <{e['address']}>" if name and name != e["address"] else str(e["address"]))
    return out


def _all_people(m: dict) -> list[str]:
    return [p for k in ("toRecipients", "ccRecipients", "bccRecipients") for p in _people(m.get(k))]


def _mail_show(m: dict) -> list[tuple[str, str]]:
    b = m.get("body") or {}
    text = str(b.get("content") or "")
    if str(b.get("contentType") or "").lower() == "html":
        text = H.html_text(text)
    show = [("Subject", str(m.get("subject") or "(none)")), ("Message", text)]
    for k, label in (("ccRecipients", "Cc"), ("bccRecipients", "Bcc"), ("replyTo", "Answers go to")):
        if m.get(k):
            show.append((label, ", ".join(_people(m[k]))))
    return show


# --- everything else: what is it, and whom does it reach -----------------------

TITLES = (      # (method or "", pattern on the shape joined by "/"), first match wins
    ("", r"/sendmail$", "Send an email"),
    ("", r"/messages/[^/]+/(reply|replyall)$", "Answer an email"),
    ("", r"/messages/[^/]+/forward$", "Forward an email"),
    ("", r"/messagerules(/|$)", "Change a mail rule (a rule can pass mail on)"),
    ("", r"/mailboxsettings(/|$)", "Change mailbox settings (automatic answers)"),
    ("", r"/(calendarpermissions|calendarsharing\w*|share)(/|$)", "Share a calendar"),
    ("", r"/events/[^/]+/(accept|decline|tentativelyaccept|cancel|forward|\w+)$", "Answer, cancel or pass on an invitation"),
    ("DELETE", r"/events/", "Delete a calendar event (guests are told)"),
    ("PATCH", r"/events/", "Change a calendar event (guests are told)"),
    ("POST", r"/events$", "Create a calendar event (guests are invited)"),
    ("", r"/invite$", "Share a file"),
    ("", r"/createlink$", "Make a sharing link"),
    ("", r"/permissions(/|$)", "Change who can open a file"),
    ("DELETE", r"^(chats|teams)/.*messages/", "Delete a Teams message"),
    ("", r"^(chats|teams)/.*messages", "Post in Teams"),
    ("PATCH", r"/items/[^/]+$", "Rename or move a file"),
    ("", r"/members(/|$)", "Change who is a member"),
    ("", r"^invitations$", "Invite a guest into the organisation"),
    ("", r"^subscriptions(/|$)", "Send change notices to a web address"),
    ("POST", r"^users$", "Create an account"),
    ("DELETE", r"^users/[^/]+$", "Delete an account"),
    ("PATCH", r"^users/[^/]+$", "Change an account"),
    ("", r"/contacts(/|$)", "Change contacts"),
    ("PATCH", r"/messages/[^/]+$", "Mark an email (its sender may get a read receipt)"),
    ("PUT", r"/content$", "Put a file where other people may see it"),
    ("", r"^chats$", "Open a Teams chat"),
    ("DELETE", r"", "Delete something in Microsoft 365"),
    ("", r"", "Change something in Microsoft 365"),
)
ABOUT = {
    "message": "subject,from,sender,replyTo,toRecipients,ccRecipients,isDraft,isReadReceiptRequested,hasAttachments",
    "event": "subject,start,end,location,organizer,attendees",
}


def _names_people(body: Any) -> bool:
    """An answer that adds people passes the original on to them."""
    if isinstance(body, dict):
        return any(k.lower().endswith("recipients") and v or _names_people(v) for k, v in body.items())
    return isinstance(body, list) and any(_names_people(x) for x in body)


def _title(method: str, shape: list[str]) -> str:
    joined = "/".join(shape)
    return next(t for m, pat, t in TITLES if m in ("", method) and re.search(pat, joined))


def _look(client: Any, segs: list[str], shape: list[str], method: str, body: Any = None) -> dict:
    """What the address points at now, by name. Read again before the send."""
    def upto(word: str) -> list[str] | None:
        # Only the plain form: a call form keeps its parts together.
        low = [s.lower() for s in segs]
        return segs[:low.index(word) + 2] if word in low and len(segs) > low.index(word) + 1 else None

    out: dict = {}
    if shape[0] in ("me", "users") and (at := upto("messages")):
        passes_on = shape[-1] in ("forward", "createforward") or (
            shape[-1] in ("reply", "replyall", "createreply", "createreplyall") and _names_people(body))
        out["mail"] = _get(client, at, [("$select", ABOUT["message"] + (",body" if passes_on else ""))])
        if passes_on:
            out["mail"]["text"] = H.html_text(str((out["mail"].pop("body", None) or {}).get("content") or ""))
        if out["mail"].get("isDraft") and shape[-1] != "attachments":
            raise Refused("bad_call", "a draft: change its usual fields at me/messages/<id>, or send it with /send")
        if out["mail"].get("hasAttachments"):
            got = _get(client, [*at, "attachments"], [("$select", "id,name,size"), ("$top", "200")]).get("value")
            out["mail"]["attachments"] = [{"name": a.get("name"), "size": a.get("size")} for a in got or []]
    elif shape[-1] == "forward" and shape[-3:-2] != ["events"]:
        # Its text could not be shown: one day of a series, a view, a group's post.
        raise Refused("bad_address", "forward an event as me/events/<id>/forward")
    elif at := upto("events"):
        passes_on = shape[-1] == "forward"
        e = _get(client, at, [("$select", ABOUT["event"] + (",body" if passes_on else ""))])
        if passes_on:
            e["text"] = H.html_text(str((e.pop("body", None) or {}).get("content") or ""))
        e["attendees"] = _people(e.get("attendees"))
        out["event"] = e
    elif shape[0] == "chats" and len(segs) > 1:
        c = _get(client, segs[:2], [("$expand", "members")])
        out["chat"] = {"topic": c.get("topic"), "chatType": c.get("chatType"),
                       "members": sorted(f"{m.get('displayName') or '?'} <{m.get('email') or 'no address'}>"
                                         for m in c.get("members") or [])}
    elif shape[0] in ("teams", "groups") and len(segs) > 1:
        out["group"] = _get(client, ["groups", segs[1]], [("$select", "displayName,mail,visibility")])
        if shape[2:3] == ["channels"] and len(segs) > 3:
            out["channel"] = _get(client, segs[:4], [("$select", "displayName,membershipType")])
    elif shape[0] == "users" and len(shape) > 1:
        out["user"] = _get(client, segs[:2], [("$select", "displayName,userPrincipalName")])
    if "items" in shape or "root" in shape or any(s.startswith("root:") for s in shape):
        place = _file_place(segs, shape, method)
        if place:
            drive, folder, _item = place
            head = ["drives", drive] if drive else ["me", "drive"]
            target = folder if folder is not None else _item
        else:
            low = [s.lower() for s in segs]
            i = low.index("items") + 2 if "items" in low else 0
            head, target = (segs[:i], []) if i else ([], None)
        if target is None:
            raise Refused("unresolved", "name the file by its id (drives/<drive>/items/<item>/...)")
        while True:
            status, raw = _call(client, "GET", H.write_address(
                [*head, *target], [("$select", "id,name,webUrl,parentReference")]))
            if status != 404 or not (place and target[:1] == ["root:"]):
                break
            target = _above(target)     # a folder that this will make
        if status != 200:
            raise Refused("unresolved", f"could not look this up first (HTTP {status})")
        f = json.loads(raw)
        out["file"] = {"id": f.get("id"), "name": f.get("name"), "where": f.get("webUrl"),
                       "folder": (f.get("parentReference") or {}).get("path")}
        if place:       # a new or changed file: everyone who can open this place gets it
            try:
                out["file"]["open to"] = _open_to(client, [*head, *target])
            except Refused:
                pass            # not told; the question still says "everyone who can open"
        if any(k.lower() == "parentreference" and k != "parentReference" for k in body or {}):
            raise Refused("bad_call", "write parentReference in its usual form")
        to = (body or {}).get("parentReference")
        if to is not None:
            # A file takes over the rights of the folder it is put in.
            if not isinstance(to, dict) or not set(to) <= {"id", "driveId"} or not to.get("id"):
                raise Refused("bad_call", "name the new folder by parentReference id (and driveId)")
            top = ["drives", str(to["driveId"])] if to.get("driveId") else (
                head if place else head[:-2])
            H.no_slash_inside([*top, str(to["id"])])
            t = _get(client, [*top, "items", str(to["id"])], [("$select", "id,name,webUrl")])
            out["new folder"] = {"name": t.get("name"), "where": t.get("webUrl"),
                                 "open to": _open_to(client, [*top, "items", str(to["id"])])}

    def trim(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: trim(x) for k, x in v.items() if not k.startswith("@odata")}
        return [trim(x) for x in v] if isinstance(v, list) else v
    return trim(out)


def _open_to(client: Any, item: list[str]) -> list[str]:
    """Who can open a file or folder, as far as Microsoft tells."""
    out = []
    got = _get(client, [*item, "permissions"])
    for p in got.get("value") or []:
        link = p.get("link") or {}
        if link.get("scope") in ("anonymous", "organization"):
            out.append({"anonymous": "anyone who has the link",
                        "organization": "everyone in the organisation who has the link"}[link["scope"]])
        rows = [p.get("grantedToV2") or p.get("grantedTo") or {},
                *(p.get("grantedToIdentitiesV2") or p.get("grantedToIdentities") or [])]
        for who in (x for r in rows for x in r.values() if isinstance(x, dict)):
            out.append(f"{who.get('displayName') or '?'} <{who.get('email') or who.get('loginName') or 'no address'}>")
    return sorted(set(out)) + (["and more people"] if got.get("@odata.nextLink") else [])


def _reached(shape: list[str], body: Any, seen: dict, method: str, path: str) -> list[str]:
    out: list[str] = [w for k in ("new folder", "file") for w in (seen.get(k) or {}).get("open to") or []]
    if "mail" in seen and shape[-1] in ("reply", "replyall"):
        m = seen["mail"]
        out += _people(m.get("replyTo")) or _people([m.get("from") or {}])
        if shape[-1] == "replyall":
            out += _all_people(m)
    if "event" in seen:
        out += seen["event"].get("attendees") or []
    if "chat" in seen:
        out += seen["chat"]["members"]
    if "channel" in seen or "group" in seen:
        out.append(f"everyone in {(seen.get('group') or {}).get('displayName')}"
                   + (f" / {seen['channel'].get('displayName')}" if "channel" in seen else ""))
    if shape[-1] == "createlink":
        scope = str((body or {}).get("scope") or "")
        out.append({"organization": "everyone in the organisation who has the link",
                    "users": "the people the link is made for"}.get(scope, "anyone who has the link"))
    out += [a for a in H.addresses_in(body) if not any(a in x for x in out)]
    if "user" in seen:
        out.append(f"{seen['user'].get('displayName')} <{seen['user'].get('userPrincipalName')}>")
    if "file" in seen and (not out or "open to" in seen["file"]):
        out.append(f"everyone who can open {seen['file'].get('where') or seen['file'].get('name')}")
    return list(dict.fromkeys(out)) or [f"Microsoft 365: {method} {path}"]


def prepare(caller: Caller, req: dict, files: list[File]) -> Prepared:
    kind = str(req.get("as") or "me")
    client, account = _client(caller.requester, req)
    method, body = str(req.get("method") or "").upper(), req.get("json")
    if method not in ("POST", "PATCH", "PUT", "DELETE"):
        raise Refused("bad_call", "POST, PATCH, PUT or DELETE")
    if (body is not None and not isinstance(body, dict)) or len(files) > 1 or (files and body is not None):
        raise Refused("bad_call", "one JSON object, or one file")
    segs, pairs = H.read_address(req.get("path"))
    H.no_slash_inside(segs)
    _plain_ids(segs)
    shape = _shape(segs)
    if NEVER_WRITTEN & set(_shape(_split(segs)[0])):
        raise Refused("not_allowed", "a turn cannot do this, not even with a yes: it would hand out a key", 403)
    if kind == "neo" and shape[:2] != ["users", client.mailbox.lower()]:
        raise Refused("not_yours", "only Neo's own mailbox", 403)
    if shape[0] in ("me", "users") and {"chats", "joinedteams"} & set(shape):
        raise Refused("bad_address", "name the chat or team itself: chats/<id>/... or teams/<id>/...")
    path = H.write_address(segs, pairs)
    content: dict = {"as": kind, "account": str(req.get("account") or ""), "method": method, "path": path}
    headers = _headers(req.get("headers"))
    headers.pop("Accept", None)
    if headers:
        content["headers"] = headers

    if shape[-1] == "send":
        # /messages/{id}/send: the whole draft is frozen, shown and compared.
        i = len(segs) - 3
        base = segs[:i]
        if method != "POST" or i < 1 or shape[i] != "messages" or not H.PLAIN_ID.fullmatch(segs[i + 1]) \
                or base not in ([segs[0]], segs[:2]) or shape[0] not in ("me", "users") \
                or (shape[0] == "users") != (len(base) == 2) or pairs or body:
            raise Refused("bad_address", "send a draft as me/messages/<id>/send")
        draft, held_files = _draft_now(client, base, segs[i + 1])
        return Prepared(account=account, recipients=_all_people(draft["message"]),
                        content={**content, "draft": draft}, files=held_files,
                        show=_mail_show(draft["message"]), title="Send an email")

    why = ""
    if kind == "me" and not files and not pairs:
        why = (_own_mail(client, method, segs, shape, body) or _own_chat(client, shape, method, body))
    if kind == "me" and not why:
        why = _own_file(client, method, segs, shape, body, pairs)
    if why:
        # Nobody is asked, so nothing has to be readable: the body stays whole.
        content["free"] = True
        if body is not None:
            content["body_file"] = True
            files = [File("request.json", json.dumps(body).encode())]
        return Prepared(account=account, recipients=[account], content=content, files=list(files),
                        show=[], title="Save in the person's own account", no_yes_needed=why)
    held_files = list(files)
    if body is not None:
        content["json"] = H.lift_files(body, held_files)

    seen = _look(client, segs, shape, method, body)
    if seen:
        content["seen"] = seen
    message = (body or {}).get("message") or (body or {}).get("Message")
    show = _mail_show(message) if isinstance(message, dict) else []
    b = (body or {}).get("body")
    if isinstance(b, dict) and str(b.get("contentType") or "").lower() == "html":
        show.append(("Text", H.html_text(str(b.get("content") or ""))))
    for f in files:
        show += H.file_preview(f)
    return Prepared(account=account, recipients=_reached(shape, body, seen, method, path),
                    content=content, show=show, files=held_files, title=_title(method, shape))


def perform(held: Held) -> dict:
    c = held.content
    try:
        client, account = _client(held.requester, c)
    except Refused as e:
        raise NotSent(str(e)) from None
    if account != held.account:
        raise NotSent("The account changed since this was asked.")
    if not c.get("free"):
        try:
            assert_can_send("ms_graph")
        except RuntimeError as e:
            raise NotSent(str(e)) from None
    segs, _pairs = H.read_address(c["path"])
    body = (json.loads(held.files[0].data) if c.get("body_file")
            else H.put_files_back(c["json"], held.files) if "json" in c else None)
    data = held.files[0].data if body is None and held.files and "draft" not in c else None
    with H.drafts_held() if "messages" in _shape(segs) else nullcontext():
        try:
            if "draft" in c:
                now, files = _draft_now(client, segs[:-3], segs[-2])
                if now != c["draft"] or files != held.files:
                    raise NotSent("The draft was changed after the question was asked. Ask again.")
            elif "seen" in c and _look(client, segs, _shape(segs), c["method"], body) != c["seen"]:
                raise NotSent("What this is about changed after the question was asked. Ask again.")
            client._access_token()
        except NotSent:
            raise
        except Exception as e:  # noqa: BLE001 - only reads so far: nothing went out
            raise NotSent(f"Could not check it once more ({type(e).__name__}).") from None
        headers = dict(c.get("headers") or {})
        if data is not None:
            headers.setdefault("Content-Type", "application/octet-stream")
        status, raw = _call(client, c["method"], c["path"], body=body, data=data, headers=headers)
    return H.written(status, raw, _clean, mail=True)


# --- Exchange administration (mail groups, shared mailboxes, forwarding) -------

def _exchange(req: dict) -> tuple[str, dict]:
    name, params = str(req.get("cmdlet") or ""), req.get("params") or {}
    if not re.fullmatch(r"[A-Z][a-z]+-[A-Za-z]+", name) or not isinstance(params, dict):
        raise Refused("bad_call", "cmdlet (Verb-Noun) and params")
    return name, params


def _exchange_call(name: str, params: dict) -> tuple[int, bytes]:
    from neo.core.conn_providers.microsoft import app_only
    from neo.domain import ms_graph
    tenant, client_id, secret = app_only(files=True)
    http = ms_graph.GraphAppOnlyClient()._http_request
    status, _t, raw = http(
        "POST", ms_graph.TOKEN_ENDPOINT_TEMPLATE.format(tenant=tenant),
        data=urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id,
                                     "client_secret": secret,
                                     "scope": "https://outlook.office365.com/.default"}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    if status != 200:
        raise NotSent(f"HTTP {status} no Exchange token")
    status, _t, raw = http(
        "POST", f"https://outlook.office365.com/adminapi/beta/{tenant}/InvokeCommand",
        json_body={"CmdletInput": {"CmdletName": name, "Parameters": params}},
        headers={"Authorization": f"Bearer {json.loads(raw)['access_token']}", "Accept": "application/json"})
    return status, raw


def exchange_read(caller: Caller, req: dict) -> dict:
    name, params = _exchange(req)
    if not H.is_super(caller.requester):
        raise Refused("not_yours", "only a super admin may use Exchange administration", 403)
    if not name.startswith("Get-"):
        raise Refused("not_a_read", "this changes something: ask for it as a send", 403)
    try:
        return H.answer(*_exchange_call(name, params), mail=True)
    except NotSent as e:
        raise Refused("no_token", str(e), 502) from None


def exchange_prepare(caller: Caller, req: dict, files: list[File]) -> Prepared:
    name, params = _exchange(req)
    if not H.is_super(caller.requester):
        raise Refused("not_yours", "only a super admin may use Exchange administration", 403)
    if files or not name.startswith(("Add-", "New-", "Set-", "Remove-", "Enable-", "Disable-", "Update-")):
        raise Refused("bad_call", "Get-... is a read; other verbs are not supported")
    return Prepared(account="the organisation's Exchange administration",
                    recipients=H.addresses_in(params, skip=()) or [f"Exchange: {name}"],
                    content={"cmdlet": name, "params": params}, show=[],
                    title=f"Exchange administration: {name}")


def exchange_perform(held: Held) -> dict:
    if not H.is_super(held.requester):
        raise NotSent("Only a super admin may do this.")
    try:
        assert_can_send("exchange")
    except RuntimeError as e:
        raise NotSent(str(e)) from None
    return H.written(*_exchange_call(held.content["cmdlet"], held.content["params"]))


register(SendPath("mail.exchange", exchange_prepare, exchange_perform, channel="email"))
register_read(ReadPath("mail.exchange", exchange_read))


def accounts(caller: Caller, args: dict) -> list[dict]:
    """The person's own accounts for mail or calendar: names, never a key."""
    from neo.domain import calendars, capabilities, mail
    mod = {"mail": mail, "calendar": calendars}.get(str(args.get("capability")))
    if mod is None:
        raise Refused("bad_call", "mail or calendar")
    if not H.same_person(args.get("person"), caller.requester):
        return []
    return [{"slug": a.slug, "protocol": a.protocol, "account": a.account, "label": a.label}
            for a in capabilities.own_accounts(caller.requester, mod.CAPABILITY, mod._declared_providers())
            if H.switched_on(caller.requester, a)]


register_read(ReadPath("mail.accounts", accounts))
register(SendPath("mail.graph", prepare, perform, channel="email"))
register_read(ReadPath("mail.graph", read))
