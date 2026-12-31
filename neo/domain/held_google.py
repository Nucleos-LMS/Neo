"""Gmail, Google Calendar, Drive and Docs for a turn: the service holds the
tokens, the turn asks. One general path, ``mail.google``, with the person's OWN
accounts only. Same shape as ``held_graph``: a read is free, own drafts and own
unshared files are free after a lookup, every other write is asked about.
"""
from __future__ import annotations

import base64
import binascii
import email
import email.policy
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext
from email.utils import getaddresses
from typing import Any

from neo.core.env_guard import assert_can_send
from neo.core.service_send import (Caller, File, Held, NotSent, Prepared, ReadPath, Refused,
                                   SendPath, register, register_read)
from neo.domain import held_common as H

PROTOCOLS = ("gmail", "google_calendar")
APIS = {        # (host, first parts of the address) -> what it is
    ("gmail.googleapis.com", ("gmail", "v1")): "gmail",
    ("www.googleapis.com", ("calendar", "v3")): "calendar",
    ("www.googleapis.com", ("drive", "v3")): "drive",
    ("www.googleapis.com", ("upload", "drive", "v3")): "drive upload",
    ("people.googleapis.com", ("v1",)): "contacts",
    ("sheets.googleapis.com", ("v4",)): "docs",
    ("docs.googleapis.com", ("v1",)): "docs",
    ("slides.googleapis.com", ("v1",)): "docs",
}
#: In a query these change who asks, where the answer goes, or the method.
NO_QUERY = {"access_token", "oauth_token", "key", "callback", "upload_id", "upload_protocol", "userip"}
OWN_LABELS = re.compile(r"INBOX|UNREAD|STARRED|IMPORTANT|Label_[A-Za-z0-9_\-]+")
FOLDER = "application/vnd.google-apps.folder"
ADDRESSING = ("to", "cc", "bcc", "from", "sender", "reply-to", "subject", "content-type",
              "content-transfer-encoding", "mime-version")
PART_HEADERS = ("content-type", "content-disposition", "content-transfer-encoding", "content-id", "mime-version")


# --- transport ---------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _http(method: str, url: str, headers: dict, data: bytes | None) -> tuple[int, bytes]:
    """The one seam to Google; tests replace it."""
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=60) as r:
            return r.getcode(), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class _Client:
    def __init__(self, requester: str, wanted: Any):
        own = H.pick_account(requester, PROTOCOLS, wanted)
        self.account = f"{own.label or requester} (Google, {own.key})"
        self._path, self._creds = own.token_path, None

    def token(self, fresh: bool = False) -> str:
        if self._creds is None:
            from neo.domain.mail_adapters import google_credentials
            self._creds = google_credentials(self._path)
        # The token file does not say when a token ends, so a write asks for a
        # fresh one first (it is never tried twice); a read finds out by a 401.
        if self._creds.refresh_token and (fresh or not self._creds.token):
            from google.auth.transport.requests import Request
            self._creds.refresh(Request())
        return self._creds.token

    def call(self, method: str, url: str, *, body: Any = None, data: bytes | None = None,
             content_type: str = "application/json", read: bool = False) -> tuple[int, bytes]:
        if body is not None:
            data = json.dumps(body).encode()
        h = {"Accept": "application/json"}
        if data is not None:
            h["Content-Type"] = content_type
        status, raw = _http(method, url, {**h, "Authorization": f"Bearer {self.token()}"}, data)
        if status == 401 and read:
            status, raw = _http(method, url, {**h, "Authorization": f"Bearer {self.token(True)}"}, data)
        return status, raw

    def get(self, url: str) -> dict:
        status, raw = self.call("GET", url, read=True)
        if status != 200:
            raise Refused("unresolved", f"could not look this up first (HTTP {status})")
        out = json.loads(raw)
        return out if isinstance(out, dict) else {}


def _place(req: dict) -> tuple[str, list[str], list[tuple[str, str]], str]:
    """(api, parts after its prefix, query, full address), rebuilt from what was read."""
    url = str(req.get("url") or "")
    m = re.fullmatch(r"https://([a-z.]+)/(.*)", url, re.S)
    if not m:
        raise Refused("bad_address", "a full https address of a Google API")
    segs, pairs = H.read_address(m[2])
    for (host, prefix), api in APIS.items():
        if m[1] == host and tuple(segs[:len(prefix)]) == prefix and len(segs) > len(prefix):
            break
    else:
        raise Refused("bad_address", "that Google service is not available to a turn", 403)
    pairs = [(k, v) for k, v in pairs if k != "$.xgafv"]
    if any(k.startswith("$") or k.lower() in NO_QUERY for k, _v in pairs):
        raise Refused("bad_address", "the address has an option that is not allowed")
    rest = segs[len(prefix):]
    if api == "gmail" and (rest[0] != "users" or len(rest) < 3 or rest[1] != "me"):
        raise Refused("not_yours", "only the person's own mailbox (users/me)", 403)
    return api, rest, pairs, f"https://{host}/{H.write_address(segs, pairs, safe=':@,!*')}"


def _json(req: dict) -> dict:
    body = req.get("body")
    if body in (None, ""):
        return {}
    try:
        out = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        raise Refused("bad_call", "the body is not JSON") from None
    if not isinstance(out, dict):
        raise Refused("bad_call", "the body is not a JSON object")
    return out


def read(caller: Caller, req: dict) -> dict:
    client = _Client(caller.requester, req.get("account"))
    api, rest, pairs, url = _place(req)
    method = str(req.get("method") or "GET").upper()
    body = None
    if method == "POST" and api == "calendar" and rest == ["freeBusy"]:
        body = _json(req)
    elif method != "GET":
        raise Refused("not_a_read", "this changes something: ask for it as a send", 403)
    clean = None
    if api == "gmail":
        if len(rest) == 3 and any(k == "q" for k, _v in pairs):
            hidden = _hidden(client)
            clean = lambda v: _without(v, hidden)  # noqa: E731
            pairs = _search(pairs)
            url = url.partition("?")[0] + "?" + urllib.parse.urlencode(pairs)
    return H.answer(*client.call(method, url, body=body, read=True), clean, mail=api == "gmail")


def _own_codes_query() -> list[str]:
    from neo.domain import own_codes
    return [f'(subject:"{s}" "shared conversation")' if s.lower() == own_codes._COMMON else f'subject:"{s}"'
            for s in own_codes.SUBJECTS]


def _search(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The person's search, without Neo's own sign-in mails. A list gives ids
    alone, and a hit (or a page that comes back short) would confirm a guessed
    piece of a code. ``fields`` and ``alt`` could drop the ids or the JSON."""
    q = " ".join(v for k, v in pairs if k == "q")
    opened: list[str] = []
    odd = q.count('"') % 2 == 1
    for c in re.sub(r'"[^"]*"', "", q):
        if c in "({":
            opened.append({"(": ")", "{": "}"}[c])
        elif c in ")}":
            odd = odd or not opened or opened.pop() != c
    if odd or opened:       # would reach out of the brackets below
        q = re.sub(r'[(){}"]', " ", q)
    q = " ".join([f"({q})" if q.strip() else "", *("-" + s for s in _own_codes_query())]).strip()
    return [(k, v) for k, v in pairs if k not in ("q", "fields", "alt")] + [("q", q)]


def _hidden(client: _Client) -> set:
    """Ids of Neo's own recent sign-in mails."""
    q = "newer_than:8d {" + " ".join(_own_codes_query()) + "}"
    got = client.get("https://gmail.googleapis.com/gmail/v1/users/me/messages?"
                     + urllib.parse.urlencode({"q": q, "maxResults": 500, "includeSpamTrash": "true"}))
    return {m[k] for m in got.get("messages") or [] for k in ("id", "threadId") if m.get(k)}


def _without(v: Any, hidden: set) -> Any:
    if not isinstance(v, dict):
        return v
    return {k: [x for x in rows if not (isinstance(x, dict) and {
                x.get("id"), x.get("threadId"), *map((x.get("message") or {}).get, ("id", "threadId"))} & hidden)]
            if isinstance(rows, list) else rows
            for k, rows in v.items() if k != "resultSizeEstimate"}


# --- mail --------------------------------------------------------------------

def _raw(message: Any) -> bytes:
    raw = message.get("raw") if isinstance(message, dict) else None
    if not isinstance(raw, str) or not raw or not re.fullmatch(r"[A-Za-z0-9_\-+/]+={0,2}", raw):
        raise Refused("bad_call", "the message must come as raw")
    try:
        return base64.urlsafe_b64decode(raw.replace("+", "-").replace("/", "_") + "=" * (-len(raw) % 4))
    except (binascii.Error, ValueError):
        raise Refused("bad_call", "the message is not base64") from None


def _letter(data: bytes) -> tuple[list[str], list[tuple[str, str]], list[File]]:
    """(everyone it goes to, what to show, attachments) of a raw message.

    Shown is what the mail server will act on, so anything two readers could
    read differently is refused: doubled address lines, odd line ends, lines
    that are no header."""
    data = data.replace(b"\r\n", b"\n")
    if b"\r" in data or b"\0" in data:
        raise Refused("bad_call", "the message has characters that are not allowed")
    head = data.partition(b"\n\n")[0]
    names = []
    for i, line in enumerate(head.split(b"\n")):
        if line[:1] in (b" ", b"\t") and i:
            continue
        m = re.match(rb"([!-9;-~]+):", line)
        if not m:
            raise Refused("bad_call", "the message has a header line that cannot be read")
        names.append(m[1].decode().lower())
    if any(names.count(n) > 1 for n in ADDRESSING) or any(n.startswith("resent-") for n in names):
        raise Refused("bad_call", "the message names its recipients or subject twice")
    msg = email.message_from_bytes(data, policy=email.policy.default)
    if len(msg.keys()) != len(names):
        raise Refused("bad_call", "the headers of the message cannot be read for certain")
    try:
        fields = {n: str(msg.get(n) or "") for n in ADDRESSING}
        found = [(a, b) for a, b in getaddresses([fields[n] for n in ("to", "cc", "bcc")]) if b]
        parts = list(msg.walk())
        texts, files = [], []
        for p in parts:
            for note in (p.preamble, p.epilogue):
                if note and note.strip():
                    texts.append(("Hidden text", note))
            if p is not msg:
                texts += [(f"Part header {k}", str(v)) for k, v in p.items()
                          if k.lower() not in PART_HEADERS or len(str(v)) > 200]
            if p.is_multipart():
                continue
            kind, name = p.get_content_type(), p.get_filename()
            body = p.get_payload(decode=True) or b""
            if kind in ("text/plain", "text/html") and not name:
                text = body.decode(p.get_content_charset() or "utf-8", errors="replace")
                texts.append(("Message", H.html_text(text) if kind == "text/html" else text))
                if kind == "text/html":
                    texts.append(("Source of the message", text))
            else:
                files.append(File((name or kind).replace("/", "_")[:200], body))
        if any(p.defects for p in parts):
            raise ValueError("defects")
    except Refused:
        raise
    except Exception:  # noqa: BLE001 - what cannot be read cannot be shown
        raise Refused("bad_call", "the message cannot be read for certain") from None
    people = [f"{a} <{b}>" if a else b for a, b in found]
    seen = {b.lower() for _a, b in found}
    header_text = re.sub(r"\n[ \t]+", " ", head.decode("utf-8", errors="replace"))
    for line in header_text.split("\n"):        # a second reading of the same lines
        if line.lower().startswith(("to:", "cc:", "bcc:")):
            people += [x for x in H.addresses_in([line]) if x.lower() not in seen]
    show = [("Subject", fields["subject"] or "(none)"), *texts]
    show += [(n.title(), fields[n]) for n in ("from", "cc", "bcc", "reply-to") if fields[n]]
    return people, [*show, ("All header lines", header_text)], files


def _own_mail(method: str, rest: list[str], pairs: list, body: dict) -> str:
    what = rest[2:]
    if what[0] == "drafts" and all(k in ("alt", "prettyPrint") for k, _ in pairs):
        if method == "DELETE" and len(what) == 2:
            return "a draft in the person's own mailbox"
        if (method, len(what)) in (("POST", 1), ("PUT", 2)) and what[1:] != ["send"]:
            if set(body) <= {"id", "message"} and set(body.get("message") or {}) <= {"raw", "threadId"}:
                return "a draft in the person's own mailbox"
    if (method == "POST" and what[0] in ("messages", "threads") and len(what) == 3 and what[2] == "modify"
            and set(body) <= {"addLabelIds", "removeLabelIds"}):
        labels = [x for v in body.values() for x in (v if isinstance(v, list) else [None])]
        if labels and all(isinstance(x, str) and OWN_LABELS.fullmatch(x) for x in labels):
            return "a mark on the person's own mail"
    return ""


def _draft_url(draft_id: str) -> str:
    return (f"https://gmail.googleapis.com/gmail/v1/users/me/drafts/{urllib.parse.quote(draft_id, safe='')}"
            "?format=raw")


# --- files -------------------------------------------------------------------

def _file(client: _Client, fid: str) -> dict:
    return client.get("https://www.googleapis.com/drive/v3/files/" + urllib.parse.quote(fid, safe="")
                      + "?supportsAllDrives=true&fields=id,name,mimeType,ownedByMe,shared,driveId,webViewLink")


def _alone(f: dict) -> bool:
    return f.get("ownedByMe") is True and f.get("shared") is False and not f.get("driveId")


def _upload(req: dict, pairs: list, files: list[File]) -> tuple[dict, bytes | None, str]:
    """(metadata, bytes, type) of an upload in any of the forms the client library makes."""
    if not files:
        return _json(req), None, ""
    kind, data = dict(pairs).get("uploadType"), files[0].data
    ctype = str(req.get("content_type") or "application/octet-stream")
    if not ctype.isprintable() or len(ctype) > 300:
        raise Refused("bad_call", "bad content type")
    if kind == "media":
        return {}, data, ctype
    if kind != "multipart":
        raise Refused("bad_call", "send the file in one piece (no resumable upload)", 413)
    whole = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\n\n" + data)
    parts = whole.get_payload() if whole.is_multipart() else []
    if len(parts) != 2:
        raise Refused("bad_call", "the upload cannot be read")
    try:
        meta = json.loads(parts[0].get_payload(decode=True))
    except (TypeError, ValueError):
        raise Refused("bad_call", "the upload cannot be read") from None
    if not isinstance(meta, dict):
        raise Refused("bad_call", "the upload cannot be read")
    return meta, parts[1].get_payload(decode=True) or b"", parts[1].get_content_type()


def _own_file(client: _Client, method: str, rest: list[str], pairs: list, meta: dict, seen: dict) -> str:
    if rest[0] != "files" or not set(k for k, _ in pairs) <= {"fields", "uploadType", "alt", "supportsAllDrives"}:
        return ""
    if not set(meta) <= {"name", "mimeType", "parents", "description"}:
        return ""
    # A file turned into a Google document can fetch pictures and pages itself.
    kind = str(meta.get("mimeType") or "")
    if kind.startswith("application/vnd.google-apps") and kind != FOLDER:
        return ""
    if method == "PATCH" and len(rest) == 2:
        ok = "parents" not in meta and _alone(seen) and (
            not str(seen.get("mimeType")).startswith("application/vnd.google-apps") or not kind and not dict(pairs).get("uploadType"))
        return "the person's own file, open to nobody else" if ok else ""
    parents = meta.get("parents") or []
    if method == "POST" and len(rest) == 1 and isinstance(parents, list) and len(parents) <= 3:
        if all(isinstance(p, str) and _alone(_file(client, p)) for p in parents):
            return "the person's own file, open to nobody else"
    return ""


# --- asking ------------------------------------------------------------------

def _title(api: str, method: str, rest: list[str]) -> str:
    joined = "/".join(rest)
    for where, pat, t in (
            ("gmail", r"/settings/", "Change mail settings (forwarding, rules, who may use the mailbox)"),
            ("gmail", r"", "Change mail"),
            ("calendar", r"/acl", "Share a calendar"),
            ("calendar", r"/events", "Delete a calendar event (guests are told)" if method == "DELETE"
             else "Create or change a calendar event (guests are told)"),
            ("calendar", r"", "Change a calendar"),
            ("drive", r"/permissions", "Change who can open a file"),
            ("drive", r"/(comments|replies)", "Comment on a file (people may be told)"),
            ("drive", r"/watch|^channels", "Send change notices to a web address"),
            ("drive", r"", "Delete a file" if method == "DELETE" else "Save a file where other people may see it"),
            ("docs", r"", "Change a document (its pictures and formulas can call out)"),
            ("contacts", r"", "Change contacts")):
        if api.startswith(where) and re.search(pat, joined):
            return t
    return "Change something in Google"


def _place_of(client: _Client, fid: str) -> dict:
    """A folder something is put in, and who can open it."""
    f = _file(client, fid)
    return {"name": f.get("name"), "where": f.get("webViewLink"), "open to": _open_to(client, fid)}


def _open_to(client: _Client, fid: str) -> list[str]:
    got = client.get("https://www.googleapis.com/drive/v3/files/" + urllib.parse.quote(fid, safe="")
                     + "/permissions?supportsAllDrives=true&pageSize=100&fields=nextPageToken,permissions(type,emailAddress,domain)")
    who = [{"anyone": "anyone who has the link", "domain": f"everyone at {p.get('domain')}"}.get(
        str(p.get("type")), str(p.get("emailAddress") or "?")) for p in got.get("permissions") or []]
    more = ["and more people"] if got.get("nextPageToken") else []
    return sorted(set(who)) + more


def _look(client: _Client, api: str, rest: list[str], pairs: list, body: dict) -> dict:
    """What the address points at now. Read again before the send."""
    if api.startswith("drive") and rest[0] == "files":
        out = {"file": _file(client, rest[1])} if len(rest) > 1 and rest[1] != "trash" else {}
        if out:
            try:
                out["file"] = {**out["file"], "open to": _open_to(client, rest[1])}
            except Refused:
                pass        # only its editors are told; the question still says "everyone who can open"
        put = [x for k, v in pairs if k == "addParents" for x in v.split(",")] + list(body.get("parents") or [])
        if len(put) > 5:
            raise Refused("too_many_folders", "Put the file in five folders or fewer at a time.")
        if put:
            out["new folder"] = [_place_of(client, str(x).strip()) for x in put]
        return out
    if api == "docs" and len(rest) > 1:
        return {"file": _file(client, rest[1].split(":")[0])}
    if api == "calendar" and rest[0] == "calendars" and len(rest) > 1:
        base = "https://www.googleapis.com/calendar/v3/calendars/" + urllib.parse.quote(rest[1], safe="")
        c = client.get(base + "?fields=id,summary")
        out: dict = {"calendar": {"id": c.get("id"), "name": c.get("summary")}}
        if rest[2:3] == ["events"] and len(rest) > 3 and rest[3] not in ("import", "quickAdd", "watch"):
            e = client.get(f"{base}/events/{urllib.parse.quote(rest[3], safe='')}")
            out["event"] = {k: e.get(k) for k in ("summary", "start", "end", "location")}
            out["event"]["guests"] = sorted(a.get("email") or "?" for a in e.get("attendees") or [])
        return out
    return {}


def prepare(caller: Caller, req: dict, files: list[File]) -> Prepared:
    client = _Client(caller.requester, req.get("account"))
    api, rest, pairs, url = _place(req)
    H.no_slash_inside(rest)
    method = str(req.get("method") or "").upper()
    if method not in ("POST", "PATCH", "PUT", "DELETE") or len(files) > 1:
        raise Refused("bad_call", "POST, PATCH, PUT or DELETE, with at most one file")
    if files and api != "drive upload":
        raise Refused("bad_call", "only Drive takes a file")
    content: dict = {"account": str(req.get("account") or ""), "method": method, "url": url}

    if api == "gmail":
        body, what = _json(req), rest[2:]
        why = _own_mail(method, rest, pairs, body)
        if why:
            return Prepared(account=client.account, recipients=[client.account],
                            content={**content, "free": True}, show=[],
                            files=[File("request.json", json.dumps(body).encode())] if body else [],
                            title="Save in the person's own mailbox", no_yes_needed=why)
        if what[-1] == "send":
            if method != "POST" or any(k != "alt" for k, _ in pairs) or what not in (["messages", "send"], ["drafts", "send"]):
                raise Refused("bad_address", "messages/send or drafts/send, without options")
            message = body.get("message") if what[0] == "drafts" else body
            thread = (message or {}).get("threadId") if isinstance(message, dict) else None
            if what[0] == "drafts":
                draft = str(body.get("id") or "")
                if not H.PLAIN_ID.fullmatch(draft) or set(body) - {"id"}:
                    raise Refused("bad_call", "send a draft by its id alone")
                now = client.get(_draft_url(draft)).get("message") or {}
                raw, thread, content["draft"] = _raw(now), now.get("threadId"), draft
            else:
                if set(body) - {"raw", "threadId"}:
                    raise Refused("bad_call", "raw and threadId only")
                raw = _raw(body)
            people, show, attached = _letter(raw)
            if thread:
                content["thread"] = str(thread)
            return Prepared(account=client.account, recipients=people, content={**content, "mail": True},
                            show=show, files=[File("message.eml", raw), *attached], title="Send an email")
        if any(w in ("import", "insert") for w in what):
            raise Refused("not_allowed", "use a draft instead", 403)
        content["json"] = body
        return Prepared(account=client.account, recipients=H.addresses_in(body) or [f"Gmail: {method} {'/'.join(what)}"],
                        content=content, show=[], title=_title(api, method, rest))

    meta, data, ctype = _upload(req, pairs, files) if api == "drive upload" else (_json(req), None, "")
    seen = _look(client, api, rest, pairs, meta)
    why = _own_file(client, method, rest, pairs, meta, seen.get("file") or {}) if api.startswith("drive") else ""
    held_files = [File(str(meta.get("name") or (seen.get("file") or {}).get("name") or "file"), data)] if data is not None else []
    if meta:
        content["json"] = meta
    if data is not None:
        content["type"] = ctype
    if why:
        return Prepared(account=client.account, recipients=[client.account], content={**content, "free": True}, show=[],
                        files=held_files, title="Save in the person's own Drive", no_yes_needed=why)
    if seen:
        content["seen"] = seen
    reach = H.addresses_in(meta) + (seen.get("event") or {}).get("guests", [])
    reach += [who for f in seen.get("new folder") or [] for who in f["open to"]]
    if "acl" in rest or "permissions" in rest:
        scope = meta.get("scope") if isinstance(meta.get("scope"), dict) else meta
        reach += [{"anyone": "anyone at all", "default": "anyone at all"}.get(str(scope.get("type")), "")]
        reach += [f"everyone at {scope[k]}" for k in ("domain", "value") if scope.get(k)]
    if seen.get("file"):
        reach += seen["file"].get("open to") or []
        reach.append(f"everyone who can open {seen['file'].get('webViewLink') or seen['file'].get('name')}")
    if seen.get("calendar"):
        reach.append(f"everyone who can see the calendar {seen['calendar'].get('name')}")
    show = [("Text", H.html_text(str(meta["description"])))] if api == "calendar" and meta.get("description") else []
    for f in held_files:
        show += H.file_preview(f)
    return Prepared(account=client.account, recipients=list(dict.fromkeys(x for x in reach if x)) or [f"Google: {method} {'/'.join(rest)}"],
                    content=content, show=show, files=held_files, title=_title(api, method, rest))


def perform(held: Held) -> dict:
    c = held.content
    try:
        client = _Client(held.requester, c["account"])
        if client.account != held.account:
            raise NotSent("The account changed since this was asked.")
        if not c.get("free"):
            assert_can_send("google")
        api, rest, pairs, url = _place(c)
    except (Refused, RuntimeError) as e:
        raise NotSent(str(e)) from None
    with H.drafts_held() if api == "gmail" else nullcontext():
        try:
            if "draft" in c:
                now = client.get(_draft_url(c["draft"])).get("message") or {}
                if _raw(now) != held.files[0].data or str(now.get("threadId") or "") != c.get("thread", ""):
                    raise NotSent("The draft was changed after the question was asked. Ask again.")
            elif "seen" in c and _look(client, api, rest, pairs, c.get("json") or {}) != c["seen"]:
                raise NotSent("What this is about changed after the question was asked. Ask again.")
            client.token(True)
        except NotSent:
            raise
        except Exception as e:  # noqa: BLE001 - only reads so far: nothing went out
            raise NotSent(f"Could not check it once more ({type(e).__name__}).") from None
        if c.get("mail"):
            message = {"raw": base64.urlsafe_b64encode(held.files[0].data).decode()}
            if c.get("thread"):
                message["threadId"] = c["thread"]
            body = {"id": c["draft"], "message": message} if "draft" in c else message
            return H.written(*client.call("POST", url, body=body), mail=True)
        if api == "gmail":
            body = json.loads(held.files[0].data) if held.files else c.get("json")
            return H.written(*client.call(c["method"], url, body=body or None), mail=True)
        if not held.files:
            return H.written(*client.call(c["method"], url, body=c.get("json")))
        data, ctype = held.files[0].data, c["type"]
        if dict(pairs).get("uploadType") == "multipart":
            mark = secrets.token_hex(24)
            data = (f"--{mark}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                    f"{json.dumps(c.get('json') or {})}\r\n--{mark}\r\nContent-Type: {ctype}\r\n\r\n"
                    ).encode() + data + f"\r\n--{mark}--\r\n".encode()
            ctype = f"multipart/related; boundary={mark}"
        return H.written(*client.call(c["method"], url, data=data, content_type=ctype))


register(SendPath("mail.google", prepare, perform, channel="email"))
register_read(ReadPath("mail.google", read))
