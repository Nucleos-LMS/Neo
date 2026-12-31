"""Buffer API wrapper for Neo / Neo.

Lets Neo manage the marketing team's social posting through Buffer's
current GraphQL API at ``https://api.buffer.com/``. This is a SHARED
marketing credential (org-owner personal API key). Its record
(neo/domain/app_records/buffer.json) carries the sharing rule: who may use it.

Buffer closed its old OAuth REST API to new app registrations, so there is
no "tap Connect and authorize" flow. The auth is the org owner's personal
API key, added on the Apps page or through a SECRET_CARD and stored at:

  - ``buffer_token.json`` — ``{"api_key": "..."}``. Its presence IS the
    authorization gate: if the file is absent, every call raises
    ``BufferDisabled``. (We deliberately do NOT use a separate
    ``buffer_enabled.flag``: the file's existence is the gate.)

Guardrail (matches the email / Teams / Slack draft-first discipline):
every post Neo creates is saved as a Buffer DRAFT (``saveToDraft: true``).
Neo NEVER auto-publishes; Buffer's own queue/approval is the human step.

Public surface (small, mirrors what Neo reaches for via Bash):

  - ``list_channels()``            → connected channels (id/service/name)
  - ``create_draft(text, ...)``    → one Buffer draft per channel; returns
                                      the created post dicts
  - ``delete_post(post_id)``       → remove a draft/post (reversible cleanup)
  - ``BufferClient``               → lower-level GraphQL helper

The GraphQL surface was verified live: root ``channels(input:
ChannelsInput!)`` and ``createPost(input: CreatePostInput!)`` with
``saveToDraft``. ``createPost`` takes a SINGLE ``channelId``, so posting to
N channels is N calls.
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from neo.core import turn_api, turn_send
from neo.core.env_guard import assert_can_send
from neo.core.service_api import ServiceApi, Session


from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
TOKEN_FILE = CREDS_DIR / "buffer_token.json"
API_URL = "https://api.buffer.com/"


class BufferDisabled(RuntimeError):
    """Raised when buffer_token.json is missing — Buffer isn't authorized."""


class BufferError(RuntimeError):
    """Raised on a GraphQL error or transport failure from Buffer."""


@dataclass
class BufferConfig:
    api_key: str

    @classmethod
    def load(cls, user: str | None = None) -> "BufferConfig":
        """``user`` is the person it is for: the sharing rule decides whether
        they may use the shared key. Nobody named is a refusal."""
        if turn_api.in_turn():
            turn_api.need("buffer", None, BufferDisabled)
            return cls(api_key="")
        from neo.core import connections
        try:
            path = connections.resolve_token_file(
                "buffer", user=connections.named_person("buffer", user), default=TOKEN_FILE)
        except connections.CredentialDenied as e:
            raise BufferDisabled(str(e)) from e
        try:
            data = json.loads((path or TOKEN_FILE).read_text())
        except FileNotFoundError:
            raise BufferDisabled(
                "Buffer is not connected. An administrator adds its API key on the "
                "Apps page (in Buffer: Settings -> API).") from None
        key = data.get("api_key")
        if not key:
            raise BufferDisabled("the saved Buffer key is empty: add it again on the Apps page")
        return cls(api_key=key)


class BufferPostGone(BufferError):
    """Buffer answered that there is no such post."""


class BufferUnsure(BufferError):
    """No clear answer came back: Buffer may have done it all the same."""


class BufferPartial(BufferError):
    """Some channels took the post, then one did not. ``posts`` are the made
    ones and ``channel_ids`` where they are: those must not get it again.
    ``unsure``: the one that did not may have taken it after all."""

    def __init__(self, why: str, posts: list[dict], channel_ids: list[str],
                 left: list[str], unsure: bool = False) -> None:
        super().__init__(why)
        self.unsure = unsure
        self.posts, self.channel_ids, self.left = posts, channel_ids, left


#: The request never reached Buffer.
_NEVER_ARRIVED = (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)

#: Errors that show the change was never made. Buffer's guide: after any other
#: one, such as UNEXPECTED, look before the change is asked for again.
_REFUSED = {"NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "UNAUTHENTICATED", "BAD_USER_INPUT", "BAD_REQUEST",
            "GRAPHQL_PARSE_FAILED", "GRAPHQL_VALIDATION_FAILED", "RATE_LIMIT_EXCEEDED", "TOO_MANY_REQUESTS"}
_REFUSALS = {"NotFoundError", "UnauthorizedError", "LimitReachedError", "InvalidInputError"}


def _no_answer(query: str, why: Any) -> BufferError:
    kind = BufferUnsure if re.match(r"\s*mutation\b", query) else BufferError
    return kind(f"no answer from Buffer: {why}")


def _raise_errors(query: str, errors: Any) -> None:
    """Gone only when that is all Buffer says, by its code. Words that merely
    sound like it, or a second problem beside it, prove nothing."""
    codes = {str((e.get("extensions") or {}).get("code") if isinstance(e, dict) else None)
             for e in (errors if isinstance(errors, list) else [errors])}
    said = json.dumps(errors)[:600]
    if codes == {"NOT_FOUND"}:
        raise BufferPostGone(said)
    raise BufferError(said) if codes <= _REFUSED else _no_answer(query, said)


def _data(query: str, body: Any) -> dict:
    """What Buffer answered. An answer nobody can read is not "not posted"."""
    if isinstance(body, dict) and body.get("errors"):
        _raise_errors(query, body["errors"])
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise _no_answer(query, "it could not be read")
    return data


class BufferClient:
    def __init__(self, config: BufferConfig | None = None, *, user: str | None = None):
        self.config = config or BufferConfig.load(user)
        self._org_id: str | None = None

    # ---- low-level ----------------------------------------------------
    def graphql(self, query: str, variables: dict | None = None) -> dict:
        if turn_api.in_turn() and not self.config.api_key:
            try:
                body = turn_api.fetch("buffer", "POST", "/", json={"query": query, "variables": variables or {}})
            except turn_send.NotSentYet as e:
                # Refused or answered with no: a clear answer. Still waiting for a
                # yes, or cut off: it can be out, or go out after this.
                clear = e.status in ("denied", "expired", "failed") or (not e.id and e.status != "unknown")
                raise (BufferError if clear else BufferUnsure)(str(e)) from e
            except urllib.error.HTTPError as e:
                raise (_no_answer(query, e) if e.code >= 500 or e.code == 408 else BufferError(str(e))) from e
            except turn_send.ReadRefused as e:
                raise BufferError(str(e)) from e
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise _no_answer(query, e) from e
            return _data(query, body)
        payload = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(
            API_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
        )
        try:
            # 120s, not 30: createPost with an image asset makes Buffer fetch
            # the image server-side DURING the mutation — image publishes
            # routinely exceeded 30s and every Publish tap 502'd with "read
            # operation timed out".
            with urllib.request.urlopen(req, timeout=120) as r:
                body = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try:
                said = e.read().decode(errors="replace")[:400]
            except (OSError, http.client.HTTPException):
                said = ""
            if e.code >= 500 or e.code == 408:      # it may have been done before that
                raise _no_answer(query, f"HTTP {e.code}: {said}") from e
            raise BufferError(f"HTTP {e.code}: {said}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, _NEVER_ARRIVED):
                raise BufferError(f"transport error: {e}") from e
            raise _no_answer(query, e.reason) from e
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise _no_answer(query, e) from e
        return _data(query, body)

    # ---- account / org ------------------------------------------------
    def organization_id(self) -> str:
        if self._org_id:
            return self._org_id
        data = self.graphql(
            "query { account { organizations { id name } } }"
        )
        orgs = (data.get("account") or {}).get("organizations") or []
        if not orgs:
            raise BufferError("no Buffer organizations on this account")
        self._org_id = orgs[0]["id"]
        return self._org_id

    def account(self) -> dict:
        return self.graphql("query { account { id email } }").get("account", {})

    # ---- channels -----------------------------------------------------
    def list_channels(self, include_disconnected: bool = False) -> list[dict]:
        q = """query($input: ChannelsInput!) {
          channels(input: $input) {
            id service displayName name type isDisconnected isLocked
          }
        }"""
        data = self.graphql(q, {"input": {"organizationId": self.organization_id()}})
        chans = data.get("channels") or []
        if not include_disconnected:
            chans = [c for c in chans if not c.get("isDisconnected")]
        return chans

    def resolve_channels(self, services: Iterable[str]) -> list[dict]:
        """Map service names (twitter/x, facebook, linkedin, ...) to channels."""
        alias = {"x": "twitter"}
        want = {alias.get(s.lower().strip(), s.lower().strip()) for s in services}
        return [c for c in self.list_channels() if c["service"] in want]

    # ---- posting (DRAFT-ONLY) -----------------------------------------
    def create_draft(
        self,
        text: str,
        channel_ids: list[str] | None = None,
        services: Iterable[str] | None = None,
        image_urls: list[str] | None = None,
        link: str | None = None,
        scheduled_at: str | None = None,
    ) -> list[dict]:
        """Create a Buffer DRAFT of ``text`` on each target channel.

        Targets are given by ``channel_ids`` OR by ``services`` (resolved to
        the org's connected channels). Always saved as a draft
        (``saveToDraft: true``) — never auto-published. Returns the created
        post dicts (id/status/channelId).

        ``image_urls`` attach image assets; ``link`` attaches a link asset.
        ``scheduled_at`` (ISO-8601) sets a due time on the draft.
        """
        return self._create_post(
            text,
            channel_ids=channel_ids,
            services=services,
            image_urls=image_urls,
            link=link,
            scheduled_at=scheduled_at,
            save_to_draft=True,
        )

    def publish(
        self,
        text: str,
        channel_ids: list[str] | None = None,
        services: Iterable[str] | None = None,
        image_urls: list[str] | None = None,
        link: str | None = None,
        scheduled_at: str | None = None,
        skip_channel_ids: Iterable[str] = (),
    ) -> list[dict]:
        """PUBLISH ``text`` LIVE to each target channel — the option-B path.

        Unlike ``create_draft`` (which parks a Buffer draft for the team to
        approve in Buffer's own queue), this actually pushes the post out:

          * ``scheduled_at`` given (ISO-8601) → ``customScheduled`` with that
            ``dueAt``: Buffer SCHEDULES the live post and publishes it itself
            at that time (survives Neo being down — Buffer owns the queue).
          * no ``scheduled_at`` → ``shareNow``: publishes immediately.

        Either way ``saveToDraft`` is FALSE, so it is a real queued/published
        post, not a draft. Guardrail elsewhere: this only runs on an explicit
        human Send of a Neo draft card (never auto-fired).

        ``skip_channel_ids`` are channels that have this post already.

        Returns the created post dicts (id/status/channelId/dueAt); raises
        :class:`BufferPartial` when only some channels took it.
        """
        assert_can_send("buffer")
        return self._create_post(
            text,
            channel_ids=channel_ids,
            services=services,
            image_urls=image_urls,
            link=link,
            scheduled_at=scheduled_at,
            save_to_draft=False,
            skip_channel_ids=skip_channel_ids,
        )

    def _create_post(
        self,
        text: str,
        *,
        channel_ids: list[str] | None,
        services: Iterable[str] | None,
        image_urls: list[str] | None,
        link: str | None,
        scheduled_at: str | None,
        save_to_draft: bool,
        skip_channel_ids: Iterable[str] = (),
    ) -> list[dict]:
        """Shared post builder for create_draft (save_to_draft=True) and
        publish (save_to_draft=False). One call per channel — Buffer's
        createPost takes a single channelId."""
        if not text or not text.strip():
            raise BufferError("post text is empty")
        if channel_ids is None:
            if not services:
                raise BufferError("provide channel_ids or services")
            channel_ids = [c["id"] for c in self.resolve_channels(services)]
        if not channel_ids:
            raise BufferError("no matching channels to post to")
        channel_ids = [c for c in channel_ids if c not in set(skip_channel_ids)]

        assets: list[dict] = []
        for u in image_urls or []:
            assets.append({"image": {"url": u}})
        if link:
            assets.append({"link": {"url": link}})

        svc_by_id = {c["id"]: c["service"] for c in self.list_channels()}

        mutation = """mutation($input: CreatePostInput!) {
          createPost(input: $input) {
            __typename
            ... on PostActionSuccess {
              post { id status channelId channelService text dueAt }
            }
            ... on NotFoundError { message }
            ... on UnauthorizedError { message }
            ... on UnexpectedError { message }
            ... on RestProxyError { message code }
            ... on LimitReachedError { message }
            ... on InvalidInputError { message }
          }
        }"""
        out: list[dict] = []
        for cid in channel_ids:
            inp: dict[str, Any] = {
                "channelId": cid,
                "text": text,
                "saveToDraft": save_to_draft,
                "assets": assets,
                "schedulingType": "automatic",
                # shareNow publishes immediately; addToQueue/customScheduled
                # queue it. saveToDraft=True keeps it a draft regardless.
                "mode": "shareNow" if not save_to_draft else "addToQueue",
            }
            if scheduled_at:
                inp["mode"] = "customScheduled"
                inp["dueAt"] = scheduled_at
            if svc_by_id.get(cid) == "facebook":
                inp["metadata"] = {"facebook": {"type": "post"}}
            try:
                payload = self.graphql(mutation, {"input": inp}).get("createPost") or {}
                if payload.get("__typename") != "PostActionSuccess":
                    kind = BufferError if payload.get("__typename") in _REFUSALS else BufferUnsure
                    raise kind(
                        f"createPost failed ({payload.get('__typename')}): "
                        f"{payload.get('message')}"
                    )
                if not (payload.get("post") or {}).get("id"):
                    # Without its id nobody could take it back.
                    raise BufferUnsure("Buffer took the post and did not say its id")
            except Exception as e:
                if not out:
                    raise
                n = len(out)
                raise BufferPartial(str(e), out, channel_ids[:n], [
                    svc_by_id.get(c) or c for c in channel_ids[n:]],
                    isinstance(e, BufferUnsure)) from e
            out.append(payload["post"])
        return out

    def get_posts(self, post_ids: Iterable[str]) -> list[dict]:
        """Read back posts by id — status plus ``externalLink``, the live
        permalink on the network itself.

        createPost does not return a permalink (the network hasn't minted one
        yet at that moment), so the URL a human actually wants to click only
        exists on a read-back. Best-effort per id: one unreadable post must not
        lose the others.
        """
        q = """query($id: PostId!) {
          post(input: {id: $id}) {
            __typename
            ... on Post { id status channelService externalLink sentAt }
          }
        }"""
        out: list[dict] = []
        for pid in post_ids:
            if not pid:
                continue
            try:
                post = self.graphql(q, {"id": str(pid)}).get("post") or {}
            except BufferError:
                continue
            if post.get("id"):
                out.append(post)
        return out

    def delete_post(self, post_id: str) -> dict:
        assert_can_send("buffer")
        m = """mutation($id: PostId!) {
          deletePost(input: {id: $id}) {
            __typename
            ... on DeletePostSuccess { id }
            ... on VoidMutationError { message }
          }
        }"""
        res = self.graphql(m, {"id": post_id}).get("deletePost") or {}
        if res.get("__typename") != "DeletePostSuccess":
            # It may be gone already: reading it says so with a code.
            self.graphql("query($id: PostId!) { post(input: {id: $id}) { __typename } }",
                         {"id": str(post_id)})
            raise BufferError(f"deletePost failed: {res.get('message')}")
        return res


# ---- module-level convenience -----------------------------------------
def _only_reads(method: str, path: str, body: Any) -> bool:
    q = body.get("query") if isinstance(body, dict) else None
    return (method == "POST" and path == "/" and isinstance(q, str)
            and re.match(r"\s*(query\b|\{)", q) is not None
            and re.search(r"mutation|subscription", q, re.I) is None)


def _open(person: str, account: str | None) -> Session:
    key = BufferConfig.load(person).api_key
    return Session("Buffer", API_URL.rstrip("/"), {"Authorization": f"Bearer {key}"}, (key,))


#: What the service needs to know (neo/domain/app_sends.py).
SERVICE_API = ServiceApi(open=_open, only_reads=_only_reads)


def list_channels(include_disconnected: bool = False, *, user: str | None = None) -> list[dict]:
    return BufferClient(user=user).list_channels(include_disconnected=include_disconnected)


def create_draft(text: str, *, user: str | None = None, **kwargs) -> list[dict]:
    return BufferClient(user=user).create_draft(text, **kwargs)


def publish(text: str, *, user: str | None = None, **kwargs) -> list[dict]:
    at = kwargs.get("scheduled_at")
    try:
        posts = BufferClient(user=user).publish(text, **kwargs)
    except BufferPartial as e:
        _settle_cards_for_publish(text, e.posts, scheduled=bool(at), user=user, part=e, at=at)
        raise
    _settle_cards_for_publish(text, posts, scheduled=bool(at), user=user)
    return posts


def post_links(posts: Iterable[dict], user: str | None = None) -> list[dict]:
    """[{service, url, id}] for posts that have a live permalink yet."""
    ids = [p.get("id") for p in posts if p.get("id")]
    if not ids:
        return []
    out: list[dict] = []
    for p in BufferClient(user=user).get_posts(ids):
        url = p.get("externalLink")
        if url:
            out.append({
                "service": p.get("channelService") or "",
                "url": url,
                "id": p.get("id"),
            })
    return out


def _settle_cards_for_publish(
    text: str, posts: list[dict], *, scheduled: bool = False, user: str | None = None,
    part: BufferPartial | None = None, at: str | None = None,
) -> None:
    """Tell this turn's own Buffer card that the post already went out.

    Neo publishes directly from a turn whenever the human says "post it" in
    the thread rather than tapping the card's button. The card used to know
    nothing about that: it stayed armed, Avery tapped Publish on something
    already live, and Buffer's duplicate guard came back as a red error.
    The publish is the event; the card should settle
    off it the way a filled cart settles into a receipt once the order lands.

    A card that has a plan in Buffer keeps it: calling it published would hide
    the planned post, which still goes out. The thread says so instead.
    ``part``: only some channels took it; the card then keeps which.

    Entirely best-effort. A publish that worked must never be reported as
    failed because the bookkeeping afterwards couldn't reach the store — this
    swallows everything, including running somewhere with no DB at all.
    """
    try:
        from neo.core import storage  # present wherever neo is importable

        task_number = storage.current_task_number()
        if not task_number:
            return
        store = storage.open_default_store()
        if store is None:
            return
        ids = [p.get("id") for p in posts if p.get("id")]
        updates: dict = {"buffer_post_ids": ids}
        if part is not None:
            made = {"channels": list(part.channel_ids), "posts": ids}
            updates = ({"buffer_part_planned": made, "buffer_due_at": at} if scheduled
                       else {"buffer_part": made})
        elif scheduled:
            due = next((p.get("dueAt") for p in posts if p.get("dueAt")), at)
            updates["buffer_scheduled"] = True
            if due:
                updates["buffer_due_at"] = due
        else:
            links = post_links(posts, user)
            if links:
                updates["buffer_post_links"] = links
        skipped: list[str] = []
        store.settle_matching_draft_cards(
            task_number, card_type="buffer", body=text,
            updates=updates, sent=not scheduled and part is None,
            unless=("buffer_scheduled", "buffer_part_planned",
                    *(("buffer_part",) if part is not None else ())),
            skipped=skipped,
        )
        if skipped:
            import time
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="vulcan",
                now=int(time.time()),
                body=f"This text was {'planned in' if scheduled else 'posted through'} Buffer "
                     "just now. A card here with the same text went to Buffer before. If it is "
                     "planned there, it still goes out as well: cancel it on the card if you "
                     "do not want both.")
    except Exception:  # noqa: BLE001 — never fail a live post over its card
        pass


def delete_post(post_id: str, user: str | None = None) -> dict:
    return BufferClient(user=user).delete_post(post_id)


if __name__ == "__main__":
    import sys

    from neo.core.connections import command_line_person
    c = BufferClient(user=command_line_person())
    print("account:", c.account())
    for ch in c.list_channels(include_disconnected=True):
        print(f"  {ch['service']:>10}  {ch['displayName']:<20} {ch['id']} "
              f"{'(disconnected)' if ch['isDisconnected'] else ''}")
    if "--test-draft" in sys.argv:
        chans = c.list_channels()
        posts = c.create_draft(
            "Neo Buffer wrapper smoke-test draft (safe to delete).",
            channel_ids=[chans[0]["id"]],
        )
        print("created draft:", posts)
        for p in posts:
            print("deleting:", c.delete_post(p["id"]))
