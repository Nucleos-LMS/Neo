"""Protocol adapters behind the mail interface — one per KIND of mail server.

Closed set, because each entry is real code. Open set of APPS on top of them:
a second Google mailbox, or a partner's Microsoft tenant, is a record that
declares ``provides=("mail:gmail",)`` and needs nothing here.

Kept out of ``mail.py`` so the interface itself imports no vendor SDK. A
caller that only wants ``NoMailAccount`` (to decide whether a mail feature is
installable) never pays for googleapiclient.
"""
from __future__ import annotations

import base64
import json
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from neo.domain.mail import MailAccount, MailError, MailNotSupported, Message

from neo.core.env_guard import assert_can_send
from neo.domain import turn_http


log = logging.getLogger("neo.mail_adapters")


def for_protocol(protocol: str) -> type[MailAccount]:
    try:
        return _ADAPTERS[protocol]
    except KeyError:
        raise MailError(
            f"unknown mail protocol {protocol!r}; this platform speaks "
            f"{', '.join(sorted(_ADAPTERS))}") from None


# --- Microsoft Graph ------------------------------------------------------

def _addrs(recipients: Any) -> list[str]:
    out = []
    for r in recipients or ():
        a = ((r or {}).get("emailAddress") or {}).get("address")
        if a:
            out.append(a)
    return out


class MicrosoftGraphMail(MailAccount):
    protocol = "microsoft_graph"

    def __init__(self, *, slug: str, address: str | None = None,
                 token_path: Path | None = None, client: Any = None):
        super().__init__(slug=slug, address=address)
        self._client = client
        self._token_path = token_path

    @property
    def client(self):
        if self._client is None:
            from neo.domain.ms_graph import GraphClient
            kw = {"token_path": self._token_path} if self._token_path else {}
            self._client = GraphClient(**kw)
        return self._client

    @staticmethod
    def _msg(raw: dict) -> Message:
        return Message(
            id=raw.get("id", ""),
            thread_id=raw.get("conversationId"),
            subject=raw.get("subject") or "",
            sender=((raw.get("from") or {}).get("emailAddress") or {}).get("address", ""),
            to=_addrs(raw.get("toRecipients")),
            cc=_addrs(raw.get("ccRecipients")),
            received_at=raw.get("receivedDateTime") or "",
            preview=raw.get("bodyPreview") or "",
            body=((raw.get("body") or {}).get("content") or ""),
            is_draft=bool(raw.get("isDraft")),
            raw=raw,
            sender_name=((raw.get("from") or {}).get("emailAddress") or {}).get("name", "") or "",
            unread=not raw.get("isRead", True),
            web_link=raw.get("webLink") or "",
            body_type=((raw.get("body") or {}).get("contentType") or "text").lower(),
        )

    def list_messages(self, folder: str = "inbox", top: int = 10) -> list[Message]:
        return [self._msg(m) for m in self.client.list_mail(folder, top=top)]

    def search(self, query: str, top: int = 10) -> list[Message]:
        return [self._msg(m) for m in self.client.search_mail(query, top=top)]

    def sweep(self, terms: list[str], days: int = 30) -> list[Message]:
        # Graph has a real server-side sweep; prefer it over the interface's
        # generic union so the provider's own dedupe/ordering is used.
        return [self._msg(m) for m in self.client.sweep_mail(terms, days=days)]

    def get(self, message_id: str) -> Message:
        m = self._msg(self.client.get_mail(message_id))
        return self._actual_sender(m)

    @staticmethod
    def _actual_sender(m: Message) -> Message:
        """Who actually SENT it, not the ``from`` principal a forwarded
        invite keeps (ms_graph.actual_sender)."""
        try:
            from neo.domain.ms_graph import actual_sender
            who = actual_sender(m.raw)
            m.sender = who.get("address") or m.sender
            m.sender_name = who.get("name") or m.sender_name
        except Exception:  # noqa: BLE001 — garnish; keep the from header
            pass
        return m

    def inbox(self, top: int = 10) -> list[Message]:
        """Inbox minus what the person already answered (moved here from the
        /api/inbox route, so that route is provider-neutral).

        Inbox-folder scope means archived/deleted mail drops out on its own.
        "Responded to" is the MAPI last-verb-executed property (0x1081), the
        signal Outlook's reply arrow uses: 102=reply, 103=reply-all (104 =
        forward stays visible). Second signal: a message the user sent LATER
        in the same conversation (clients that don't stamp the MAPI verb)."""
        import urllib.parse as _up
        g = self.client
        params = _up.urlencode({
            "$top": "25",
            "$orderby": "receivedDateTime desc",
            "$expand": ("singleValueExtendedProperties"
                        "($filter=id eq 'Integer 0x1081')"),
        })
        resp = g._graph_call("GET", f"/me/mailFolders/inbox/messages?{params}")
        sent_params = _up.urlencode({
            "$top": "50",
            "$orderby": "sentDateTime desc",
            "$select": "conversationId,sentDateTime",
        })
        latest_sent: dict[str, str] = {}
        try:
            sresp = g._graph_call(
                "GET", f"/me/mailFolders/sentitems/messages?{sent_params}")
            for s in (sresp.get("value", []) if isinstance(sresp, dict) else []):
                cid = s.get("conversationId")
                when = s.get("sentDateTime") or ""
                if cid and when > latest_sent.get(cid, ""):
                    latest_sent[cid] = when
        except Exception:  # noqa: BLE001 — sent-join is best-effort
            pass
        out: list[Message] = []
        for raw in (resp.get("value", []) if isinstance(resp, dict) else []):
            verb = next((p.get("value")
                         for p in (raw.get("singleValueExtendedProperties") or [])
                         if "0x1081" in (p.get("id") or "")), None)
            if verb in ("102", "103"):
                continue
            replied_after = latest_sent.get(raw.get("conversationId") or "", "")
            if replied_after and replied_after > (raw.get("receivedDateTime") or ""):
                continue
            out.append(self._actual_sender(self._msg(raw)))
            if len(out) >= top:
                break
        return out

    def _move(self, message_id: str, destination: str) -> str | None:
        import urllib.parse as _up
        moved = self.client._graph_call(
            "POST", f"/me/messages/{_up.quote(message_id, safe='')}/move",
            json_body={"destinationId": destination})
        # Graph gives the moved copy a NEW id.
        return (moved or {}).get("id")

    def archive(self, message_id: str) -> str | None:
        return self._move(message_id, "archive")

    def unarchive(self, message_id: str) -> str | None:
        return self._move(message_id, "inbox")

    def thread(self, message: Message | str) -> list[Message]:
        cid = message.thread_id if isinstance(message, Message) else message
        if not cid:
            raise MailError("no conversation id to thread on")
        return [self._msg(m) for m in self.client.list_conversation(cid)]

    def list_attachments(self, message_id: str) -> list[dict]:
        return list(self.client.list_attachments(message_id))

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        return self.client.get_attachment_content(message_id, attachment_id)

    def list_drafts(self) -> list[Message]:
        return [self._msg(m) for m in self.client.list_drafts()]

    def create_draft(self, *, to=None, subject="", body="", cc=None,
                     in_reply_to=None, reply_all=True) -> Message:
        kw: dict[str, Any] = {"subject": subject, "body": body}
        if in_reply_to:
            # reply-all by default keeps every original To/Cc; passing
            # to/cc here would silently strip the thread down to a list we
            # guessed at.
            kw["in_reply_to"] = in_reply_to
            kw["reply_all"] = reply_all
        else:
            kw["to"] = to or []
            if cc:
                kw["cc"] = cc
        return self._msg(self.client.create_draft(**kw))

    def update_draft(self, draft_id: str, **fields: Any) -> Message:
        return self._msg(self.client.update_draft(draft_id, **fields))

    def delete_message(self, message_id: str) -> None:
        assert_can_send("mail")
        self.client.delete_message(message_id)

    def send_draft(self, draft_id: str) -> None:
        assert_can_send("mail")
        self.client.send_draft(draft_id)


# --- Gmail ----------------------------------------------------------------

def google_credentials(token_path: Path | None):
    """Credentials for a Google OAuth token file — shared by the Gmail and
    Google Calendar adapters (one connection, several capabilities)."""
    if not token_path:
        raise MailError("google: no token path resolved")
    if turn_http.in_turn():
        return turn_http.GoogleKey(token_path)      # a turn holds no key
    tok = json.loads(Path(token_path).read_text())
    # Refresh MUST use the client that ISSUED this refresh_token — it is
    # embedded in the token file. oauth_client.json is a DIFFERENT OAuth
    # client, and refreshing with it returns unauthorized_client, which
    # reads as a revoked connection and forces a spurious re-sign-in.
    cli: dict = {}
    if not (tok.get("client_id") and tok.get("client_secret")):
        try:
            raw = json.loads((Path(token_path).parent / "oauth_client.json").read_text())
            cli = raw.get("installed") or raw.get("web") or {}
        except Exception:  # noqa: BLE001 — token-only fields are enough
            cli = {}
    from google.oauth2.credentials import Credentials

    return Credentials(
        token=tok.get("access_token") or tok.get("token"),
        refresh_token=tok.get("refresh_token"),
        token_uri=tok.get("token_uri") or cli.get("token_uri")
        or "https://oauth2.googleapis.com/token",
        client_id=tok.get("client_id") or cli.get("client_id"),
        client_secret=tok.get("client_secret") or cli.get("client_secret"),
        scopes=_token_scopes(token_path) or None,
    )


def _token_scopes(token_path: Path | None) -> list[str]:
    """Scopes recorded in a Google token file ("scope" string or "scopes"
    list). Empty when unknown — callers treat unknown as "don't pre-refuse"."""
    if not token_path:
        return []
    try:
        tok = json.loads(Path(token_path).read_text())
    except Exception:  # noqa: BLE001
        return []
    sc = tok.get("scope") or tok.get("scopes") or ""
    if isinstance(sc, str):
        return sc.split()
    return [str(x) for x in sc]


_GMAIL_DRAFT_SCOPES = ("https://www.googleapis.com/auth/gmail.compose",
                       "https://www.googleapis.com/auth/gmail.modify",
                       "https://mail.google.com/")
_GMAIL_MODIFY_SCOPES = ("https://www.googleapis.com/auth/gmail.modify",
                        "https://mail.google.com/")


class GmailMail(MailAccount):
    protocol = "gmail"

    def __init__(self, *, slug: str, address: str | None = None,
                 token_path: Path | None = None, service: Any = None):
        super().__init__(slug=slug, address=address)
        self._service = service
        self._token_path = token_path

    @property
    def service(self):
        if self._service is None:
            self._service = self._build(self._token_path)
        return self._service

    @staticmethod
    def _build(token_path: Path | None):
        from googleapiclient.discovery import build
        return build("gmail", "v1", credentials=google_credentials(token_path),
                     cache_discovery=False)

    def _require_scope(self, any_of: tuple[str, ...], what: str) -> None:
        """Refuse up front when the grant visibly lacks the scope, so a
        read-only connection says "reconnect with compose" instead of a 403
        from Google mid-turn. Unknown scopes (no token on record, an injected
        test service) do not pre-refuse; Google remains the final word."""
        have = _token_scopes(self._token_path)
        if have and not any(s in have for s in any_of):
            raise MailNotSupported(
                f"gmail: {what} needs one of {', '.join(any_of)}; this "
                f"connection ({self.slug}) was granted {', '.join(have)}. "
                f"Reconnect {self.slug} with the compose scope.")

    # -- normalization
    @staticmethod
    def _header(payload: dict, name: str) -> str:
        for h in (payload or {}).get("headers", ()):
            if (h.get("name") or "").lower() == name.lower():
                return h.get("value") or ""
        return ""

    @classmethod
    def _body_text(cls, payload: dict) -> str:
        """Prefer text/plain, fall back to text/html, walking multiparts."""
        if not payload:
            return ""
        mime = payload.get("mimeType") or ""
        data = ((payload.get("body") or {}).get("data")) or ""
        if data and mime.startswith("text/"):
            try:
                return base64.urlsafe_b64decode(data).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 — a bad part is not a bad message
                return ""
        parts = payload.get("parts") or ()
        for want in ("text/plain", "text/html"):
            for p in parts:
                if (p.get("mimeType") or "") == want:
                    got = cls._body_text(p)
                    if got:
                        return got
        for p in parts:                       # nested multipart
            got = cls._body_text(p)
            if got:
                return got
        return ""

    @staticmethod
    def _received_iso(raw: dict) -> str:
        """ISO 8601 UTC from Gmail's internalDate (epoch ms), so received_at
        sorts and parses like every other provider's (the Date header is
        RFC 2822 and sender-controlled)."""
        ms = raw.get("internalDate")
        if not ms:
            return ""
        try:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc) \
                .strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, OverflowError):
            return ""

    @classmethod
    def _body_and_type(cls, payload: dict) -> tuple[str, str]:
        """Body text plus whether it came from an HTML part (the inbox reader
        turns HTML into text; plain stays as-is)."""
        if cls._find_part(payload, "text/plain"):
            return cls._body_text(payload), "text"
        text = cls._body_text(payload)
        return text, ("html" if cls._find_part(payload, "text/html") else "text")

    @classmethod
    def _find_part(cls, payload: dict, mime: str) -> bool:
        if not payload:
            return False
        if (payload.get("mimeType") or "") == mime and \
                (payload.get("body") or {}).get("data"):
            return True
        return any(cls._find_part(p, mime) for p in (payload.get("parts") or ()))

    @classmethod
    def _msg(cls, raw: dict) -> Message:
        from email.utils import parseaddr
        payload = raw.get("payload") or {}
        split = lambda v: [a.strip() for a in v.split(",") if a.strip()]  # noqa: E731
        name, addr = parseaddr(cls._header(payload, "From"))
        labels = raw.get("labelIds") or ()
        body, body_type = cls._body_and_type(payload)
        return Message(
            id=raw.get("id", ""),
            thread_id=raw.get("threadId"),
            subject=cls._header(payload, "Subject"),
            sender=addr or cls._header(payload, "From"),
            sender_name=name,
            unread="UNREAD" in labels,
            web_link=(f"https://mail.google.com/mail/#all/{raw.get('id')}"
                      if raw.get("id") else ""),
            body_type=body_type,
            to=split(cls._header(payload, "To")),
            cc=split(cls._header(payload, "Cc")),
            received_at=cls._received_iso(raw) or cls._header(payload, "Date"),
            preview=raw.get("snippet") or "",
            body=body,
            is_draft="DRAFT" in labels,
            raw=raw,
        )

    def _get_raw(self, message_id: str, fmt: str = "full") -> dict:
        return self.service.users().messages().get(
            userId="me", id=message_id, format=fmt).execute()

    def _list(self, *, q: str | None = None, label: str | None = None,
              top: int = 10) -> list[Message]:
        kw: dict[str, Any] = {"userId": "me", "maxResults": top}
        if q:
            kw["q"] = q
        if label:
            kw["labelIds"] = [label]
        res = self.service.users().messages().list(**kw).execute()
        return [self._msg(self._get_raw(m["id"]))
                for m in (res.get("messages") or ())]

    def list_messages(self, folder: str = "inbox", top: int = 10) -> list[Message]:
        return self._list(label=(folder or "inbox").upper(), top=top)

    def search(self, query: str, top: int = 10) -> list[Message]:
        return self._list(q=query, top=top)

    def get(self, message_id: str) -> Message:
        return self._msg(self._get_raw(message_id))

    def thread(self, message: Message | str) -> list[Message]:
        tid = message.thread_id if isinstance(message, Message) else message
        if not tid:
            raise MailError("no thread id")
        res = self.service.users().threads().get(userId="me", id=tid).execute()
        return [self._msg(m) for m in (res.get("messages") or ())]

    def list_attachments(self, message_id: str) -> list[dict]:
        raw = self._get_raw(message_id)
        out = []
        for p in ((raw.get("payload") or {}).get("parts") or ()):
            if p.get("filename"):
                out.append({"id": (p.get("body") or {}).get("attachmentId"),
                            "name": p["filename"],
                            "size": (p.get("body") or {}).get("size"),
                            "contentType": p.get("mimeType")})
        return out

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        res = self.service.users().messages().attachments().get(
            userId="me", messageId=message_id, id=attachment_id).execute()
        return base64.urlsafe_b64decode(res.get("data") or "")

    def list_drafts(self) -> list[Message]:
        self._require_scope(_GMAIL_DRAFT_SCOPES + (
            "https://www.googleapis.com/auth/gmail.readonly",), "list_drafts")
        res = self.service.users().drafts().list(userId="me").execute()
        out = []
        for d in (res.get("drafts") or ()):
            m = self._msg(self._get_raw(d["message"]["id"]))
            m.raw["draft_id"] = d["id"]
            out.append(m)
        return out

    @staticmethod
    def _raw_mime(*, to, subject, body, cc=None, headers=None) -> str:
        msg = MIMEMultipart("alternative")
        msg["To"] = ", ".join(to or [])
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        for k, v in (headers or {}).items():
            if v:
                msg[k] = v
        html = "".join(f"<p>{b}</p>" for b in body.split("\n\n") if b.strip())
        # BOTH parts, each with an EXPLICIT subtype: MIMEText(body) defaults
        # to 'plain', which is how drafts shipped with bare, unclickable URLs.
        msg.attach(MIMEText(body, "plain"))
        msg.attach(MIMEText(html or f"<p>{body}</p>", "html"))
        return base64.urlsafe_b64encode(msg.as_bytes()).decode()

    def archive(self, message_id: str) -> str | None:
        self._require_scope(_GMAIL_MODIFY_SCOPES, "archive")
        self.service.users().messages().modify(
            userId="me", id=message_id,
            body={"removeLabelIds": ["INBOX"]}).execute()
        return message_id          # Gmail keeps the id across label moves

    def unarchive(self, message_id: str) -> str | None:
        self._require_scope(_GMAIL_MODIFY_SCOPES, "unarchive")
        self.service.users().messages().modify(
            userId="me", id=message_id,
            body={"addLabelIds": ["INBOX"]}).execute()
        return message_id

    def create_draft(self, *, to=None, subject="", body="", cc=None,
                     in_reply_to=None, reply_all=True) -> Message:
        self._require_scope(_GMAIL_DRAFT_SCOPES, "create_draft")
        headers, thread_id = {}, None
        if in_reply_to:
            parent = self.get(in_reply_to)
            thread_id = parent.thread_id
            mid = self._header(parent.raw.get("payload") or {}, "Message-ID")
            headers = {"In-Reply-To": mid, "References": mid}
            if not subject:
                subject = parent.subject if parent.subject.lower().startswith("re:") \
                    else f"Re: {parent.subject}"
            if reply_all and not to:
                to = [parent.sender] + [a for a in parent.to if a != self.address]
                cc = cc or parent.cc
        message: dict[str, Any] = {
            "raw": self._raw_mime(to=to, subject=subject, body=body, cc=cc,
                                  headers=headers)}
        if thread_id:
            message["threadId"] = thread_id
        res = self.service.users().drafts().create(
            userId="me", body={"message": message}).execute()
        m = self._msg(self._get_raw(res["message"]["id"]))
        m.raw["draft_id"] = res["id"]
        return m

    def update_draft(self, draft_id: str, **fields: Any) -> Message:
        self._require_scope(_GMAIL_DRAFT_SCOPES, "update_draft")
        current = self.service.users().drafts().get(
            userId="me", id=draft_id, format="full").execute()
        msg = current.get("message") or {}
        base = self._msg(msg)
        body = {"message": {
            "threadId": msg.get("threadId"),
            "raw": self._raw_mime(
                to=fields.get("to", base.to),
                subject=fields.get("subject", base.subject),
                body=fields.get("body", base.body),
                cc=fields.get("cc", base.cc)),
        }}
        res = self.service.users().drafts().update(
            userId="me", id=draft_id, body=body).execute()
        m = self._msg(self._get_raw(res["message"]["id"]))
        m.raw["draft_id"] = res["id"]
        return m

    def delete_message(self, message_id: str) -> None:
        assert_can_send("mail")
        self.service.users().messages().trash(userId="me", id=message_id).execute()

    def send_draft(self, draft_id: str) -> None:
        # The Gmail path matters most: googleapiclient talks over httplib2, so
        # it never touches urllib.request.urlopen and NO urlopen-level guard
        # can see it. This call is the only thing standing in front of it.
        assert_can_send("mail")
        self.service.users().drafts().send(userId="me", body={"id": draft_id}).execute()


_ADAPTERS: dict[str, type[MailAccount]] = {
    MicrosoftGraphMail.protocol: MicrosoftGraphMail,
    GmailMail.protocol: GmailMail,
}
