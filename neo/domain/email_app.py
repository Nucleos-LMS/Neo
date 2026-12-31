"""App-only (client-credentials) Microsoft Graph client for the shared Neo mailbox.

Unlike ``neo/domain/ms_graph.py`` (which is DELEGATED — it acts as the signed-in user and reads
THEIR mailbox), this client authenticates as the APPLICATION using the
client-credentials grant and operates on the SHARED bot mailbox
(org setting ``assistant_mailbox``) via the ``/users/{mailbox}/...`` Graph endpoints.

Why app-only here:
  * the assistant mailbox is a shared service mailbox, not a person. There is no
    interactive user to consent on its behalf, so a delegated refresh-token flow
    doesn't fit. Client-credentials lets the daemon read + send for that mailbox
    headlessly.
  * The flip side is that app-only is BROAD (it can reach every mailbox in the
    tenant), so the application registration's APPLICATION permissions
    (Mail.Read + Mail.Send) MUST be admin-consented and ideally scoped down with
    an Exchange ApplicationAccessPolicy limiting the app to echo@ only. Until
    that grant + consent lands, every call here will 403 — which is expected and
    handled gracefully (see GraphAppError).

Token acquisition:
  POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token
    grant_type=client_credentials
    scope=https://graph.microsoft.com/.default
    client_id=MICROSOFT_CLIENT_ID
    client_secret=MICROSOFT_CLIENT_SECRET
App-only tokens are NOT refreshable (no refresh_token); you just request a new
one. We cache it in-memory until ~60s before expiry, then re-request.

All HTTP goes through one ``_http_request`` seam so tests monkeypatch it and no
network/credentials are touched.
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import setting
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from neo.domain import provider_breaker as _breaker
from neo.domain import turn_http

from neo.core.env_guard import assert_can_send


log = logging.getLogger("neo.domain.email_app")

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_ENDPOINT_TEMPLATE = (
    "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
)
DEFAULT_SCOPE = "https://graph.microsoft.com/.default"

# Re-request the app token this many seconds before its stamped expiry so a
# call never races the 1-hour lifetime to a mid-flight 401.
EXPIRY_SKEW_SECS = 60


def echo_mailbox() -> str:
    """The shared mailbox UPN this client operates on."""
    v = (setting("MAILBOX") or "").strip().lower()
    if v:
        return v
    from neo.core import org_config
    return org_config.assistant_mailbox()


class GraphAppCredentialError(RuntimeError):
    """Raised when client-credentials config (client id/secret/tenant) is absent."""


class GraphAppError(RuntimeError):
    """Raised for non-2xx Graph responses (including the expected 403 before the
    Mail.Read / Mail.Send APPLICATION permissions are admin-consented)."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class GraphDegraded(GraphAppError, _breaker.ProviderDegraded):
    """Poll-mode call skipped (or failed) because Microsoft Graph is
    degraded; see neo.domain.provider_breaker."""

    def __init__(self, provider: str, scope: str, reason: str):
        # Not super(): GraphAppError's own __init__ chains to super() and
        # would land on ProviderDegraded.__init__ through this class's MRO.
        RuntimeError.__init__(self, f"{provider} degraded ({scope}): {reason}")
        self.status = 503
        self.provider = provider
        self.scope = scope
        self.reason = reason


class AppOnlyGraphClient:
    """Client-credentials Graph client bound to a single shared mailbox.

    Construct with no args in production — config resolves from env. Tests pass
    explicit creds + a fake ``_http_request`` to avoid network.
    """

    def __init__(
        self,
        *,
        tenant_id: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        mailbox: str | None = None,
        graph_base: str = GRAPH_BASE,
        now_fn: Callable[[], float] = time.time,
    ):
        if not (tenant_id and client_id and client_secret):
            # Org settings, then MICROSOFT_* env (never the client file: this
            # client never read it).
            from neo.core.conn_providers.microsoft import app_only as _app_only
            _t, _c, _s = _app_only(files=False)
            tenant_id, client_id = tenant_id or _t, client_id or _c
            client_secret = client_secret or _s
        self.tenant_id = tenant_id or ""
        self.client_id = client_id or ""
        self.client_secret = client_secret
        self.mailbox = (mailbox or echo_mailbox()).strip().lower()
        self.graph_base = graph_base.rstrip("/")
        self._now = now_fn
        self._token: dict[str, Any] | None = None  # {access_token, expires_at}
        self.timeout: float = 60.0
        # Poll mode (see neo.domain.provider_breaker): set by for_polling().
        self.poll_provider: str | None = None
        self.poll_scope: str = "*"

    PROVIDER = "microsoft"
    # Class-level defaults as well as the __init__ assignments: tests (and
    # the odd caller) build a client with __new__ and never run __init__.
    timeout: float = 60.0
    poll_provider: str | None = None
    poll_scope: str = "*"
    turn_person: str = ""

    def held_as(self) -> tuple[str, str]:
        return "neo", ""

    def for_polling(self, scope: str | None = "*") -> "AppOnlyGraphClient":
        """Poll mode for a UI poller: short per-call timeout and the shared
        (microsoft, scope) breaker. Same shape as ms_graph.GraphClient."""
        self.timeout = _breaker.POLL_TIMEOUT
        self.poll_provider = self.PROVIDER
        self.poll_scope = (str(scope or "").strip().lower() or "*")
        return self

    def _poll_guard(self) -> None:
        if self.poll_provider:
            _breaker.check(self.poll_provider, self.poll_scope, GraphDegraded)

    def _poll_failed(self, reason: BaseException | str) -> GraphDegraded:
        _breaker.trip(self.poll_provider or self.PROVIDER, self.poll_scope, reason)
        return GraphDegraded(self.poll_provider or self.PROVIDER, self.poll_scope, str(reason)[:300])

    # ---- token plumbing -------------------------------------------------

    def _fetch_app_token(self) -> dict[str, Any]:
        if not (self.tenant_id and self.client_id and self.client_secret):
            raise GraphAppCredentialError(
                "app-only Graph requires MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID "
                "and MICROSOFT_CLIENT_SECRET — one or more is missing."
            )
        endpoint = TOKEN_ENDPOINT_TEMPLATE.format(tenant=self.tenant_id)
        form = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": DEFAULT_SCOPE,
        }
        data = urllib.parse.urlencode(form).encode()
        status, body, _raw = self._http_request(
            "POST", endpoint, data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status >= 400:
            raise GraphAppError(
                f"client-credentials token request failed: HTTP {status}: "
                f"{body[:300]}",
                status=status,
            )
        try:
            tok = json.loads(body)
        except json.JSONDecodeError as e:
            raise GraphAppError(f"token endpoint returned non-JSON: {e}") from e
        expires_in = int(tok.get("expires_in", 3600))
        self._token = {
            "access_token": tok["access_token"],
            "expires_at": int(self._now()) + expires_in,
        }
        log.info("email_app: acquired app-only token (expires_in=%ds)", expires_in)
        return self._token

    def _access_token(self) -> str:
        if self._token is None and turn_http.in_turn():
            return "held-by-service"
        tok = self._token
        if tok is None or tok.get("expires_at", 0) - int(self._now()) <= EXPIRY_SKEW_SECS:
            tok = self._fetch_app_token()
        return tok["access_token"]

    # ---- HTTP seam (monkeypatched in tests) -----------------------------

    def _http_request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        json_body: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, str, bytes]:
        """Single HTTP seam for both Graph calls and token acquisition.

        Returns (status, body_text, body_bytes); 4xx/5xx come back as status
        codes rather than raising so callers branch on 401/403/404."""
        if turn_http.in_turn():
            return turn_http.graph(self, method, url, data=data, json_body=json_body, headers=headers)
        headers = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return resp.getcode(), raw.decode(errors="replace"), raw
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, raw.decode(errors="replace"), raw

    def _graph_call(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        expect_json: bool = True,
    ) -> Any:
        """One Graph round-trip with a single 401-triggered token refresh+retry."""
        # HARD STOP under pytest: a test suite can run in a shell where real
        # credentials are reachable, and its onboarding path would then send
        # real mail. Tests must never reach live mail. No mutating Graph call may ever run from a test.
        #
        # The one safe exception is a test that has replaced the `_http_request`
        # transport seam ON THIS INSTANCE (monkeypatch.setattr(client,
        # "_http_request", fake)) — there is then no code path from here to the
        # network, so a payload-shape assertion cannot deliver mail. The check
        # is deliberately `self.__dict__`, not `getattr`: the real transport is
        # a class-level method, so only a per-instance override (i.e. a stub)
        # satisfies it. A path holding the real bound method still trips the
        # guard.
        if (
            method.upper() != "GET"
            and os.environ.get("PYTEST_CURRENT_TEST")
            and "_http_request" not in self.__dict__
        ):
            raise RuntimeError(
                "email_app: mutating Graph call blocked under pytest "
                f"({method} {path})"
            )
        url = path if path.startswith("http") else f"{self.graph_base}/{path.lstrip('/')}"

        def _do(token: str) -> tuple[int, str, bytes]:
            return self._http_request(
                method, url, json_body=json_body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )

        self._poll_guard()
        try:
            status, body, _raw = _do(self._access_token())
            if status == 401:
                log.info("email_app: %s %s 401, re-acquiring token and retrying",
                         method, path)
                self._token = None
                status, body, _raw = _do(self._access_token())
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if self.poll_provider:
                raise self._poll_failed(e) from e
            raise
        if self.poll_provider and _breaker.status_is_transport_failure(status):
            raise self._poll_failed(
                f"Graph {method} {path} failed: HTTP {status}: "
                + (body[:200] if body else "(no response body)"))

        if status == 204 or not body:
            return None
        if status >= 400:
            raise GraphAppError(
                f"Graph {method} {path} failed: HTTP {status}: {body[:300]}",
                status=status,
            )
        if not expect_json:
            return body
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise GraphAppError(
                f"Graph {method} {path} returned non-JSON: {e}: {body[:200]}"
            ) from e

    def _mailbox_path(self, suffix: str) -> str:
        mb = urllib.parse.quote(self.mailbox)
        return f"/users/{mb}/{suffix.lstrip('/')}"

    # ---- public wrappers ------------------------------------------------

    def list_inbox(
        self, *, top: int = 25, since_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Recent inbox messages, newest first.

        ``since_iso`` filters on receivedDateTime ge that ISO-8601 UTC stamp
        (e.g. "2026-06-12T00:00:00Z") to bound the poll window.
        """
        params = {
            "$top": str(top),
            "$orderby": "receivedDateTime desc",
            "$select": (
                "id,conversationId,internetMessageId,subject,receivedDateTime,"
                "from,toRecipients,ccRecipients,bodyPreview,isDraft,isRead,webLink"
            ),
        }
        if since_iso:
            params["$filter"] = f"receivedDateTime ge {since_iso}"
        qs = urllib.parse.urlencode(params, safe="$,: ")
        resp = self._graph_call(
            "GET", self._mailbox_path(f"mailFolders/inbox/messages?{qs}")
        )
        return resp.get("value", []) if isinstance(resp, dict) else []

    def list_sent(self, *, top: int = 25) -> list[dict[str, Any]]:
        """Recent SENT messages, newest first. Threading needs this: a message
        echo@ itself sent lives only in Sent Items, so an inbox-only scan
        can't find the thread a follow-up should reply into (
        consecutive as-Neo mails on one topic each started a new thread)."""
        params = {
            "$top": str(top),
            "$orderby": "sentDateTime desc",
            "$select": (
                "id,conversationId,internetMessageId,subject,sentDateTime,"
                "from,toRecipients,ccRecipients,bodyPreview,webLink"
            ),
        }
        qs = urllib.parse.urlencode(params, safe="$,: ")
        resp = self._graph_call(
            "GET", self._mailbox_path(f"mailFolders/sentitems/messages?{qs}")
        )
        return resp.get("value", []) if isinstance(resp, dict) else []

    def get_message(self, message_id: str) -> dict[str, Any]:
        """Full message: body + from/to/cc + conversationId/internetMessageId."""
        params = urllib.parse.urlencode({
            "$select": (
                "id,conversationId,internetMessageId,subject,receivedDateTime,"
                "from,toRecipients,ccRecipients,body,bodyPreview,isDraft,"
                # The receiving MTA's DMARC/DKIM verdict: the email channel
                # will not map From: to a user without it.
                "internetMessageHeaders"
            ),
        }, safe="$,:")
        return self._graph_call(
            "GET",
            self._mailbox_path(f"messages/{urllib.parse.quote(message_id)}?{params}"),
        ) or {}

    def conversation_participants(
        self, conversation_id: str, *, exclude: list[str] | None = None,
        top: int = 50,
    ) -> list[str]:
        """Every human address that has appeared on THIS mailbox's copies of a
        conversation — the From, To and Cc of every message in it, across
        folders — minus the mailbox itself.

        WHY THIS EXISTS. "Reply-all" is Graph's
        replyAll, which addresses the recipients of the ONE message it anchors
        on. echo@ is almost never a recipient of the real group thread: people
        FORWARD a thread to Neo, or reply to Neo directly. So echo@'s copy of
        a five-person thread is a two-person message, and a reply-all anchored
        there faithfully goes to two people, silently dropping
        the other three.

        The union across the conversation is the closest thing echo@ can know
        to the real participant list: anyone who wrote into the thread, or was
        addressed on any message of it, is on it. Addresses quoted inside a
        FORWARDED body are NOT recoverable here — they were never Graph
        recipients of anything echo@ holds — so this narrows the gap, it does
        not close it. Callers should add the requester/owner explicitly.
        """
        if not conversation_id:
            return []
        skip = {a.strip().lower() for a in (exclude or []) if a and a.strip()}
        if self.mailbox:
            skip.add(self.mailbox.strip().lower())
        # conversationId is base64-ish and routinely carries '+' and '=';
        # urlencode the whole filter so it survives the query string, and
        # escape any single quote so it cannot break out of the literal.
        safe_id = conversation_id.replace("'", "''")
        qs = urllib.parse.urlencode({
            "$filter": f"conversationId eq '{safe_id}'",
            "$select": "from,toRecipients,ccRecipients",
            "$top": str(int(top)),
        })
        try:
            resp = self._graph_call("GET", self._mailbox_path(f"messages?{qs}"))
        except Exception as e:  # noqa: BLE001 — never block a send on this
            log.warning("email_app: conversation_participants failed conv=%s err=%s",
                        conversation_id, e)
            return []
        out: list[str] = []
        for msg in (resp or {}).get("value", []) or []:
            found = [addr_of(msg.get("from"))]
            found += addrs_of(msg.get("toRecipients"))
            found += addrs_of(msg.get("ccRecipients"))
            for addr in found:
                if addr and addr not in skip:
                    skip.add(addr)   # doubles as the seen-set
                    out.append(addr)
        return out

    def _voice(self, body_html: str, context: str) -> str:
        """THE SEND CHOKE POINT for the assistant's voice (email_voice): a
        mail transmitted from the assistant mailbox never closes with a
        human's name, and first-person promises are logged. Every send
        method below passes its body through here. A mailbox that is not
        the assistant's (send-via-user) is left alone."""
        from neo.domain.email_voice import guard_outbound_html
        return guard_outbound_html(body_html, mailbox=self.mailbox, context=context)

    def reply_to_message(self, message_id: str, *, body_html: str) -> None:
        """Reply in-thread to a message as the shared mailbox (Mail.Send).

        Uses /messages/{id}/reply which preserves conversationId, the
        In-Reply-To / References headers and quotes the original — so Neo's
        reply lands in the SAME email thread the sender sees.
        """
        body_html = self._voice(body_html, "reply")
        self._graph_call(
            "POST",
            self._mailbox_path(f"messages/{urllib.parse.quote(message_id)}/reply"),
            json_body={"comment": body_html},
            expect_json=False,
        )
        log.info("email_app: replied to message id=%s as %s", message_id, self.mailbox)

    def reply_all_to_message(
        self, message_id: str, *, body_html: str, cc: list[str] | None = None,
        to: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[str]] | None:
        """Reply-all in-thread as the shared mailbox (Mail.Send). Uses
        /messages/{id}/replyAll so Graph auto-addresses every thread participant
        (original sender + To + Cc, minus echo@) and preserves conversationId +
        In-Reply-To/References so it lands in the SAME thread everyone sees.

        ``cc`` adds recipients ON TOP of the auto-addressed reply-all set — used
        to guarantee the owner keeps a copy even if they weren't already on the
        thread. NOTE: passing ``message.ccRecipients`` to the /replyAll action
        REPLACES the auto-cc set (drops the other participants), so when we need
        to add cc we instead create a reply-all DRAFT (Graph populates it with
        every participant), APPEND our cc to that populated list, then send —
        which preserves everyone AND adds the owner.

        ``attachments`` are ``{name, contentType, content: bytes}`` dicts carried
        over from the staging draft the human approved. They force the draft
        path (the one-shot /replyAll action can't carry files) and are POSTed
        onto the draft before it sends.

        RETURNS the recipient set the message actually went to,
        ``{"to": [...], "cc": [...]}`` — or None on the fast path, where the
        one-shot action never tells us. Callers report THAT instead of claiming
        a send reached "the whole thread" (which is
        false when a reply reached two of five people)."""
        body_html = self._voice(body_html, "replyAll")
        mid_q = urllib.parse.quote(message_id)
        cc = [a for a in (cc or []) if a]
        to = [a for a in (to or []) if a]
        attachments = list(attachments or [])

        # ``to`` REPLACES the auto-addressed recipient set, for "send it to Jordan
        # only". It still goes through createReplyAll + PATCH + send, so the
        # message keeps conversationId and In-Reply-To/References and lands IN
        # THE THREAD. (Do not use send_mail for a narrowed send: it produces a
        # STANDALONE email outside the conversation, which is no use as a
        # reply.)
        if not cc and not to and not attachments:
            # Fast path: no extra recipients — the plain replyAll action already
            # auto-addresses all participants.
            self._graph_call(
                "POST", self._mailbox_path(f"messages/{mid_q}/replyAll"),
                json_body={"comment": body_html}, expect_json=False,
            )
            log.info("email_app: replied-all to message id=%s as %s", message_id, self.mailbox)
            return None

        # Merge path: create the reply-all draft (fully auto-addressed), then
        # append our cc without clobbering the participant set.
        draft = self._graph_call(
            "POST", self._mailbox_path(f"messages/{mid_q}/createReplyAll"),
            json_body={},
        )
        draft_id = (draft or {}).get("id")
        if not draft_id:
            raise GraphAppError("createReplyAll returned no draft id")
        auto_to = (draft or {}).get("toRecipients") or []
        existing = (draft or {}).get("ccRecipients") or []
        have = {
            (r.get("emailAddress") or {}).get("address", "").lower() for r in existing
        }
        merged = list(existing)
        for a in cc:
            if a.lower() not in have:
                merged.append({"emailAddress": {"address": a}})
                have.add(a.lower())
        dq = urllib.parse.quote(draft_id)
        # Set the body + the merged cc on the draft, then send it.
        patch: dict[str, Any] = {
            "body": {"contentType": "HTML", "content": body_html},
            "ccRecipients": merged,
        }
        if to:
            patch["toRecipients"] = [{"emailAddress": {"address": a}} for a in to]
            patch["ccRecipients"] = [
                {"emailAddress": {"address": a}} for a in cc
            ]  # narrowing means narrowing: don't keep the auto-cc set
        self._graph_call(
            "PATCH", self._mailbox_path(f"messages/{dq}"),
            json_body=patch,
        )
        # Files BEFORE send: once /send fires the message is gone and a missing
        # attachment can't be added. If one fails to attach we abandon the draft
        # rather than send a message the human approved WITH files WITHOUT them.
        for att in attachments:
            try:
                self._attach_file(dq, att)
            except Exception as e:  # noqa: BLE001
                try:
                    self._graph_call(
                        "DELETE", self._mailbox_path(f"messages/{dq}"),
                        expect_json=False,
                    )
                except Exception:  # noqa: BLE001 — best-effort cleanup
                    pass
                raise GraphAppError(
                    f"couldn't attach {att.get('name') or 'file'!r} to the reply: {e}"
                ) from e
        self._graph_call(
            "POST", self._mailbox_path(f"messages/{dq}/send"),
            expect_json=False,
        )
        log.info(
            "email_app: replied-all (+cc %s, %d attachment(s)) to message id=%s as %s",
            cc, len(attachments), message_id, self.mailbox,
        )
        return {
            "to": addrs_of(patch.get("toRecipients") or auto_to),
            "cc": addrs_of(patch.get("ccRecipients")),
        }

    def _attach_file(self, draft_id_q: str, att: dict[str, Any]) -> None:
        """POST one {name, contentType, content: bytes} onto a draft."""
        import base64 as _b64
        body: dict[str, Any] = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": att.get("name") or "attachment",
            "contentBytes": _b64.b64encode(att.get("content") or b"").decode("ascii"),
        }
        if att.get("contentType"):
            body["contentType"] = att["contentType"]
        self._graph_call(
            "POST", self._mailbox_path(f"messages/{draft_id_q}/attachments"),
            json_body=body,
        )

    def send_mail(
        self, *, to: list[str], subject: str, body_html: str,
        cc: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        save_to_sent: bool = True,
    ) -> None:
        """Send a fresh email from the shared mailbox (Mail.Send).

        ``save_to_sent=False`` keeps no copy in Sent Items: for mail whose
        body is a credential for someone else (a Neo setup link), the
        sender must not end up storing it.

        ``attachments`` are ``{name, contentType, content: bytes}`` dicts, sent
        inline on the message (sendMail caps the whole request near 4 MB —
        callers size-check before getting here)."""
        assert_can_send("email")
        body_html = self._voice(body_html, "send_mail")
        import base64 as _b64
        msg: dict[str, Any] = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": body_html},
            "toRecipients": [
                {"emailAddress": {"address": a}} for a in to if a
            ],
        }
        if cc:
            msg["ccRecipients"] = [
                {"emailAddress": {"address": a}} for a in cc if a
            ]
        if attachments:
            msg["attachments"] = [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": a.get("name") or "attachment",
                    "contentType": a.get("contentType") or "application/octet-stream",
                    "contentBytes": _b64.b64encode(a.get("content") or b"").decode("ascii"),
                }
                for a in attachments
            ]
        self._graph_call(
            "POST", self._mailbox_path("sendMail"),
            json_body={"message": msg, "saveToSentItems": bool(save_to_sent)},
            expect_json=False,
        )
        log.info("email_app: sent mail to=%s subject=%r as %s", to, subject, self.mailbox)


# ---- parsing helpers (pure; used by the channel) ---------------------------

def addr_of(recipient: dict[str, Any] | None) -> str:
    """Extract a lowercased address from a Graph recipient/emailAddress dict."""
    if not recipient:
        return ""
    ea = recipient.get("emailAddress") if "emailAddress" in recipient else recipient
    return ((ea or {}).get("address") or "").strip().lower()


def addrs_of(recipients: list[dict[str, Any]] | None) -> list[str]:
    return [a for a in (addr_of(r) for r in (recipients or [])) if a]
