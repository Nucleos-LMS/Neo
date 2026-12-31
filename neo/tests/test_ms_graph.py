"""Tests for neo/domain/ms_graph.py — Microsoft Graph delegated-access client.

Covers acceptance criteria from bugs/ms-graph-integration.md, section 5:
  - test_graph_token_refresh: 401 retry + near-expiry preemptive refresh
  - test_graph_resolve_external_user_returns_none: 404 → None, doesn't raise
  - test_graph_dry_run_does_not_call_upload: dry_run=True makes no POST/PUT
  - test_graph_permission_map_separates_internal_vs_guest: classification split
  - test_atomic_token_persist: concurrent refresh writers don't corrupt the file

All HTTP is mocked via the _http_request seam; no real Graph token or network
needed. Token files live in tmp_path so a test run can't touch the production
credentials dir.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest
from neo.domain.ms_graph import (  # noqa: E402
    GraphAPIError,
    GraphClient,
    GraphCredentialError,
    GraphDisabled,
    NOT_ALLOW_FORWARD_PROP,
)


# ---- helpers -------------------------------------------------------------


def _write_token(
    path: Path,
    *,
    expires_at: int,
    access: str = "at-old",
    refresh: str = "rt-old",
    tenant: str = "tenant-abc",
    client_id: str = "client-abc",
) -> None:
    path.write_text(json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires_at,
        "issued_at": int(time.time()) - 60,
        "scope": "openid offline_access Files.ReadWrite.All",
        "token_type": "Bearer",
        "tenant_id": tenant,
        "client_id": client_id,
    }))


def _refresh_body(
    access: str = "at-new", refresh: str = "rt-new", expires_in: int = 3600,
) -> str:
    return json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": expires_in,
        "scope": "openid offline_access Files.ReadWrite.All",
        "token_type": "Bearer",
    })


def _make_client(
    tmp_path: Path,
    *,
    expires_at: int,
    require_flag: bool = False,
) -> GraphClient:
    token_path = tmp_path / "ms_graph_token.json"
    flag_path = tmp_path / "ms_graph_enabled.flag"
    _write_token(token_path, expires_at=expires_at)
    flag_path.touch()
    client = GraphClient(
        token_path=token_path,
        flag_path=flag_path,
        require_flag=require_flag,
    )
    # Don't shell out to setfacl in unit tests.
    client._preserve_perms = lambda path: None  # type: ignore[assignment]
    return client


# ---- (1) refresh on 401 + preemptive refresh ------------------------------


def test_graph_token_refresh_on_401(tmp_path):
    """A Graph 401 must trigger a refresh + single retry with the new token,
    and the rotated refresh_token must be persisted back to disk."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    state = {"refreshed": False}
    calls: list[tuple[str, str]] = []
    auth_headers_seen: list[str] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        calls.append((method, url))
        if "oauth2/v2.0/token" in url:
            state["refreshed"] = True
            body = _refresh_body()
            return 200, body, body.encode()
        # Graph endpoint
        auth_headers_seen.append((headers or {}).get("Authorization", ""))
        if not state["refreshed"]:
            err = json.dumps({"error": {"code": "InvalidAuthenticationToken"}})
            return 401, err, err.encode()
        ok = json.dumps({"value": [{"id": "site-1", "displayName": "Exampleco"}]})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]

    sites = client.list_sites()
    assert sites and sites[0]["id"] == "site-1"

    refresh_calls = [c for c in calls if "oauth2/v2.0/token" in c[1]]
    graph_calls = [c for c in calls if "graph.microsoft.com" in c[1]]
    assert len(refresh_calls) == 1, "401 must trigger exactly one refresh"
    assert len(graph_calls) == 2, "Graph call must be retried once after refresh"

    # The retry used the freshly-issued access token, not the stale one.
    assert auth_headers_seen[0] == "Bearer at-old"
    assert auth_headers_seen[1] == "Bearer at-new"

    # Rotated refresh token persisted to disk.
    persisted = json.loads((tmp_path / "ms_graph_token.json").read_text())
    assert persisted["access_token"] == "at-new"
    assert persisted["refresh_token"] == "rt-new"


def test_graph_token_refresh_on_near_expiry(tmp_path):
    """Token within EXPIRY_SKEW_SECS of expiry must refresh BEFORE the call,
    so production never races a mid-flight 401."""
    # Token expires in 5s — well within the 60s skew window.
    client = _make_client(tmp_path, expires_at=int(time.time()) + 5)
    calls: list[tuple[str, str]] = []
    bearer_used: dict[str, str] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        calls.append((method, url))
        if "oauth2/v2.0/token" in url:
            body = _refresh_body(access="at-fresh")
            return 200, body, body.encode()
        bearer_used["auth"] = (headers or {}).get("Authorization", "")
        ok = json.dumps({"value": []})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    client.list_sites()

    # First call must be the token refresh, not the Graph call.
    assert "oauth2/v2.0/token" in calls[0][1], (
        "near-expiry token must refresh first; got " + str(calls)
    )
    # Only one refresh — preemptive, not preemptive-then-401-then-refresh.
    refreshes = [c for c in calls if "oauth2/v2.0/token" in c[1]]
    assert len(refreshes) == 1
    assert bearer_used["auth"] == "Bearer at-fresh", (
        "Graph call must use the freshly-refreshed access token"
    )


# ---- (2) external user resolves to None -----------------------------------


def test_graph_resolve_external_user_returns_none(tmp_path):
    """An email not in the tenant directory must produce None, not an
    exception — the mirror plan uses this to categorize emails into
    'internal users' vs 'guest invites needed'."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    calls: list[str] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        calls.append(url)
        if "/users/alex" in url:
            ok = json.dumps({
                "id": "aad-alex",
                "displayName": "Alex Example",
                "userPrincipalName": "alex@example.com",
            })
            return 200, ok, ok.encode()
        if "/users/" in url:
            # Graph's 404 shape for non-tenant identifiers.
            err = json.dumps({"error": {
                "code": "Request_ResourceNotFound",
                "message": "Resource not found.",
            }})
            return 404, err, err.encode()
        return 500, "unexpected", b"unexpected"

    client._http_request = fake_request  # type: ignore[assignment]

    internal = client.resolve_user("alex@example.com")
    external = client.resolve_user("mailbox1121@mail.example")
    blank = client.resolve_user("")
    malformed = client.resolve_user("not-an-email")

    assert internal is not None and internal["id"] == "aad-alex"
    assert external is None, "external email must resolve to None, not raise"
    assert blank is None, "empty email must short-circuit to None"
    assert malformed is None, "non-email input must short-circuit to None"


def test_graph_resolve_user_other_errors_still_raise(tmp_path):
    """A 500 from the directory should NOT be silently swallowed as None —
    only 404 means 'user not in tenant'."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        if "oauth2/v2.0/token" in url:
            body = _refresh_body()
            return 200, body, body.encode()
        err = "internal server error"
        return 500, err, err.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    with pytest.raises(GraphAPIError):
        client.resolve_user("alex@example.com")


# ---- (3) dry_run does not POST / PUT --------------------------------------


def test_graph_dry_run_does_not_call_upload(tmp_path):
    """dry_run=True must not hit any state-changing endpoint. The plan
    should reflect what WOULD happen using GETs only (resolve_user)."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    methods_seen: list[str] = []
    paths_seen: list[str] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        methods_seen.append(method)
        paths_seen.append(url)
        if "/users/" in url:
            email = url.rsplit("/users/", 1)[-1]
            if email.startswith("alex") or email.startswith("drew"):
                ok = json.dumps({"id": f"aad-{email}", "displayName": email})
                return 200, ok, ok.encode()
            err = json.dumps({"error": {"code": "Request_ResourceNotFound"}})
            return 404, err, err.encode()
        # Anything that isn't a user lookup is a write — fail loudly so a
        # regression that hits POST/PUT under dry_run is impossible to
        # miss.
        return 500, "DRY-RUN VIOLATION", b"DRY-RUN VIOLATION"

    client._http_request = fake_request  # type: ignore[assignment]

    plan = client.mirror_drive_folder_to_sharepoint(
        sp_site_id="site-1",
        sp_parent_id="root",
        folder_name="Acme proposal",
        files=[
            {"name": "Proposal.pdf", "size": 1234, "content": b"x" * 1234},
            {"name": "Cover.docx", "size": 9000, "content": b"y" * 9000},
        ],
        permission_emails=[
            "alex@example.com",
            "drew@example.com",
            "mailbox1122@mail.example",
        ],
        drive_folder_id="g-drive-abc",
        # dry_run=True is the default per the ticket; pin it explicitly
        # so a future default change still fails this test loudly.
        dry_run=True,
    )

    # No POST / PUT / PATCH / DELETE made it out the door.
    write_verbs = {"POST", "PUT", "PATCH", "DELETE"}
    illegal = [
        (m, p) for m, p in zip(methods_seen, paths_seen) if m in write_verbs
    ]
    assert not illegal, (
        f"dry_run=True must not issue write requests; got {illegal}"
    )

    # The plan still contains the would-do data for Alex's review.
    assert plan["dry_run"] is True
    assert plan["executed"] is False
    assert plan["would_create_folder"]["name"] == "Acme proposal"
    assert {f["name"] for f in plan["would_copy_files"]} == {
        "Proposal.pdf", "Cover.docx",
    }


# ---- (4) classification of internal vs guest ------------------------------


def test_graph_permission_map_separates_internal_vs_guest(tmp_path):
    """The plan must categorize permission emails into internal AAD users
    vs external guest-invite-needed addresses — Alex-feedback: he wants to
    see who's getting a guest invite vs a same-tenant grant BEFORE any
    state changes."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        if "/users/" in url:
            email = url.rsplit("/users/", 1)[-1]
            tenant_users = {
                "alex@example.com": ("aad-alex", "Alex Example"),
                "drew@example.com": ("aad-drew", "Drew Example"),
            }
            if email in tenant_users:
                uid, name = tenant_users[email]
                ok = json.dumps({"id": uid, "displayName": name})
                return 200, ok, ok.encode()
            err = json.dumps({"error": {"code": "Request_ResourceNotFound"}})
            return 404, err, err.encode()
        return 500, "unexpected", b"unexpected"

    client._http_request = fake_request  # type: ignore[assignment]

    plan = client.mirror_drive_folder_to_sharepoint(
        sp_site_id="site-1",
        sp_parent_id="root",
        folder_name="Acme proposal",
        files=[],
        permission_emails=[
            "alex@example.com",
            "mailbox1123@mail.example",
            "drew@example.com",
            "mailbox986@mail.example",
        ],
        dry_run=True,
    )

    share = plan["would_share_with"]
    internal_emails = {x["email"] for x in share["internal"]}
    assert internal_emails == {"alex@example.com", "drew@example.com"}
    # Internal entries carry the resolved AAD id so Alex can see we
    # mapped to the right account.
    aad_ids = {x["aad_user_id"] for x in share["internal"]}
    assert aad_ids == {"aad-alex", "aad-drew"}

    assert set(share["guest_invites"]) == {
        "mailbox1123@mail.example", "mailbox986@mail.example",
    }
    # No overlap between buckets — an email is in exactly one.
    assert not (internal_emails & set(share["guest_invites"]))


def test_classify_permission_emails_direct(tmp_path):
    """classify_permission_emails is exposed standalone so callers can
    show the split without committing to the full mirror plan."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        if "/users/in@example.com" in url:
            ok = json.dumps({"id": "aad-in", "displayName": "Insider"})
            return 200, ok, ok.encode()
        err = json.dumps({"error": {"code": "Request_ResourceNotFound"}})
        return 404, err, err.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    cls = client.classify_permission_emails(["in@example.com", "out@x.com"])
    assert [u["email"] for u in cls["internal"]] == ["in@example.com"]
    assert cls["guest_invites"] == ["out@x.com"]


# ---- (5) atomic token persist ---------------------------------------------


def test_atomic_token_persist(tmp_path):
    """Concurrent refreshers must not corrupt the token file. Same contract
    readai_search holds: many writers + a continuous reader → reader never
    sees a half-written or empty file, and no .tmp leftovers."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    token_path = tmp_path / "ms_graph_token.json"
    big = "x" * 50_000  # widen any corruption window
    errors: list[str] = []
    stop = threading.Event()

    def writer(n):
        for _ in range(40):
            client._save_token({
                "access_token": f"at-{n}",
                "refresh_token": f"rt-{n}",
                "expires_at": 1,
                "scope": "openid",
                "token_type": "Bearer",
                "pad": big,
            })

    def reader():
        while not stop.is_set():
            try:
                doc = json.loads(token_path.read_text())
                # An incomplete write would yield empty / missing keys
                # rather than valid JSON; both shapes are caught.
                assert "access_token" in doc
            except (json.JSONDecodeError, OSError, AssertionError) as e:
                errors.append(repr(e))

    rt = threading.Thread(target=reader)
    rt.start()
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    stop.set()
    rt.join()

    assert not errors, (
        f"concurrent reads saw a corrupt/partial file: {errors[:3]}"
    )
    final = json.loads(token_path.read_text())
    assert final["access_token"].startswith("at-")
    # No .tmp leftovers (os.replace + cleanup contract).
    leftovers = list(tmp_path.glob(".ms_graph_token.*.tmp"))
    assert not leftovers, f"atomic write leaked temp files: {leftovers}"


# ---- additional safety: disabled flag, missing token ---------------------


def test_graph_disabled_when_flag_missing(tmp_path):
    """require_flag=True (production default) must refuse to load a token
    when the gate flag is absent — same security model as
    clickup_enabled.flag and readai_enabled.flag."""
    token_path = tmp_path / "ms_graph_token.json"
    _write_token(token_path, expires_at=int(time.time()) + 9999)
    # Deliberately no flag file.
    client = GraphClient(
        token_path=token_path,
        flag_path=tmp_path / "ms_graph_enabled.flag",
        require_flag=True,
    )
    with pytest.raises(GraphDisabled):
        client._load_token()


def test_graph_missing_token_file_raises_credential_error(tmp_path):
    """A missing token file is a setup error, not a 'try again' situation —
    raise GraphCredentialError so callers can render a useful message
    instead of a generic IOError."""
    client = GraphClient(
        token_path=tmp_path / "does-not-exist.json",
        flag_path=tmp_path / "ms_graph_enabled.flag",
        require_flag=False,
    )
    with pytest.raises(GraphCredentialError):
        client._load_token()


# ---- mirror execution path (dry_run=False) -------------------------------


# ---- Outlook mail --------------------------------------------------------
#
# Covers the "Add Outlook Mail + Calendar to ms_graph.py — replace Superhuman
# / Google Calendar on the critical path for work account" ticket. Each test
# locks in one Graph endpoint contract so a refactor that ships the wrong
# verb/path/body shape is caught at unit-test time rather than at Alex's
# inbox.


def test_outlook_create_draft_posts_html_message_to_me_messages(tmp_path):
    """create_draft must POST /me/messages with toRecipients shaped as
    [{emailAddress:{address}}], a body block, and HTML contentType — that's
    the Graph contract; sending a flat 'to' string silently 400s."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        ok = json.dumps({"id": "msg-1", "webLink": "https://outlook/draft/1"})
        return 201, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    draft = client.create_draft(
        to=["mailbox1125@mail.example"],
        cc="drew@example.com",
        subject="Acme proposal review",
        body="<p>Hi Dave</p>",
    )

    assert draft["id"] == "msg-1"
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/me/messages")
    body = captured["json_body"]
    assert body["subject"] == "Acme proposal review"
    assert body["body"] == {
        "contentType": "HTML", "content": "<p>Hi Dave</p>",
    }
    assert body["toRecipients"] == [
        {"emailAddress": {"address": "mailbox1125@mail.example"}},
    ]
    assert body["ccRecipients"] == [
        {"emailAddress": {"address": "drew@example.com"}},
    ]
    assert body["bccRecipients"] == []


def test_outlook_update_draft_patches_only_provided_fields(tmp_path):
    """PATCH /me/messages/{id} must only carry the fields the caller passed
    — passing None for cc must NOT clobber an existing cc list."""
    from typing import Any as _Any  # local alias to satisfy type comment
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, _Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        ok = json.dumps({"id": "msg-1"})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    client.update_draft("msg-1", body="<p>Updated</p>")

    assert captured["method"] == "PATCH"
    assert captured["url"].endswith("/me/messages/msg-1")
    # Only the body field was patched; subject / recipients absent.
    assert captured["json_body"] == {
        "body": {"contentType": "HTML", "content": "<p>Updated</p>"},
    }


@pytest.mark.allow_send
def test_outlook_send_draft_posts_send_endpoint_with_no_body(tmp_path):
    """send_draft must POST /me/messages/{id}/send with no body, and
    must accept Graph's 202 / 204 response (no JSON expected)."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        # Graph returns 202 Accepted with no body for /send.
        return 202, "", b""

    client._http_request = fake_request  # type: ignore[assignment]
    result = client.send_draft("msg-1")

    assert result is None  # expect_json=False + empty body → None
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/me/messages/msg-1/send")
    assert captured["json_body"] is None, (
        "send_draft must POST with an empty body — Graph rejects a JSON "
        "payload here"
    )


def test_outlook_list_drafts_scopes_to_drafts_folder(tmp_path):
    """list_drafts must hit /me/mailFolders/drafts/messages — the
    'UPDATE, NEVER DUPLICATE' rule depends on finding existing drafts;
    if we list /me/messages instead we'd see sent + inbox + everything."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured_urls: list[str] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured_urls.append(url)
        ok = json.dumps({"value": [
            {"id": "d1", "subject": "Re: Acme", "toRecipients": []},
        ]})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    drafts = client.list_drafts(top=10)

    assert drafts and drafts[0]["id"] == "d1"
    assert "/me/mailFolders/drafts/messages" in captured_urls[0]
    assert "%24top=10" in captured_urls[0] or "$top=10" in captured_urls[0]


def test_outlook_search_mail_uses_dollar_search_query(tmp_path):
    """search_mail must encode the query as $search="..." — Graph's KQL
    search requires the quoted form; a bare value yields a 400."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured_urls: list[str] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured_urls.append(url)
        ok = json.dumps({"value": [{"id": "m1", "subject": "Acme proposal"}]})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    msgs = client.search_mail("Acme proposal")

    assert msgs[0]["id"] == "m1"
    url = captured_urls[0]
    assert "/me/messages" in url
    # $search must appear with the quoted value (url-encoded).
    assert "%24search=%22Acme+proposal%22" in url or '$search="Acme proposal"' in url


def test_outlook_create_draft_in_reply_to_uses_createreply(tmp_path):
    """When in_reply_to is set, the path is /me/messages/{id}/createReply
    + PATCH the new draft with the body. That preserves the thread's
    conversationId so the reply lands inline in Outlook instead of
    starting a fresh thread."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    actions: list[tuple[str, str]] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        actions.append((method, url))
        if "/createReply" in url:
            ok = json.dumps({"id": "reply-1", "conversationId": "c-77"})
            return 201, ok, ok.encode()
        # PATCH the body into the new draft.
        ok = json.dumps({"id": "reply-1"})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    out = client.create_draft(
        to="mailbox1125@mail.example",
        subject="Re: Acme",
        body="<p>Following up</p>",
        in_reply_to="orig-msg-99",
    )

    assert out["id"] == "reply-1"
    # Order: createReply first (returns the new draft id), then PATCH body.
    verbs = [a[0] for a in actions]
    paths = [a[1] for a in actions]
    assert verbs[0] == "POST" and "/me/messages/orig-msg-99/createReply" in paths[0]
    assert verbs[1] == "PATCH" and "/me/messages/reply-1" in paths[1]


# ---- Outlook calendar ----------------------------------------------------


def test_outlook_list_calendar_events_uses_calendarview_with_window(tmp_path):
    """list_calendar_events must hit /me/calendarView (not /me/events) so
    recurring events are expanded into instances; missing this means
    Alex's weekly 1:1s never appear in the day's events list."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        ok = json.dumps({"value": [
            {"id": "e1", "subject": "1:1 with Skyler",
             "start": {"dateTime": "2026-06-05T15:00:00"}},
        ]})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    events = client.list_calendar_events(
        start="2026-06-05T00:00:00",
        end="2026-06-06T00:00:00",
        time_zone="America/Los_Angeles",
    )

    assert events and events[0]["id"] == "e1"
    url = captured["url"]
    assert "/me/calendarView" in url
    # The window bounds are PINNED to the requested zone. A naive bound is
    # UTC to Graph, so without the offset this Pacific day was really
    # 5pm->5pm and every evening event fell outside it.
    assert "startDateTime=2026-06-05T00%3A00%3A00-07%3A00" in url
    assert "endDateTime=2026-06-06T00%3A00%3A00-07%3A00" in url
    # Prefer header carries the requested time zone so Graph formats
    # response timestamps in PT.
    assert captured["headers"].get("Prefer") == (
        'outlook.timezone="America/Los_Angeles"'
    )


def test_calendar_view_window_is_pinned_to_the_requested_zone(tmp_path):
    """A naive wall-clock window must be sent WITH the zone's offset.

    Prefer: outlook.timezone formats the response
    but does not reinterpret startDateTime/endDateTime, which Graph reads as
    UTC. A Pacific "Oct 2 all day" request therefore covered Oct 1 5pm ->
    Oct 2 5pm, hiding a late-afternoon event from the availability view.
    """
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["url"] = url
        ok = json.dumps({"value": []})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]

    client.list_calendar_events(
        start="2026-10-02T00:00:00", end="2026-10-02T23:59:59",
        time_zone="America/Los_Angeles",
    )
    assert "startDateTime=2026-10-02T00%3A00%3A00-07%3A00" in captured["url"]
    assert "endDateTime=2026-10-02T23%3A59%3A59-07%3A00" in captured["url"]

    # An explicitly-zoned bound is left exactly as the caller wrote it, so
    # every UTC-isoformat caller (meeting_scan, triage) is
    # byte-identical to before.
    client.list_calendar_events(
        start="2026-10-02T00:00:00+00:00", end="2026-10-03T00:00:00+00:00",
        time_zone="America/Los_Angeles",
    )
    assert "startDateTime=2026-10-02T00%3A00%3A00%2B00%3A00" in captured["url"]

    # No time_zone at all -> untouched (Graph's documented UTC default).
    client.list_calendar_events(
        start="2026-10-02T00:00:00", end="2026-10-03T00:00:00",
    )
    assert "startDateTime=2026-10-02T00%3A00%3A00&" in captured["url"]


# Gated: POST /me/events MAILS EVERY ATTENDEE. This test
# drives it with the transport mocked to assert the request shape.
@pytest.mark.allow_send
def test_outlook_create_event_posts_attendees_and_start_end_with_tz(tmp_path):
    """create_event must shape attendees as [{emailAddress:{address},type}]
    and stamp start/end with timeZone — Graph rejects naive timestamps
    without a timeZone."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        ok = json.dumps({"id": "evt-1", "subject": "Acme kickoff"})
        return 201, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    event = client.create_event(
        subject="Acme kickoff",
        start="2026-06-10T10:00:00",
        end="2026-06-10T10:30:00",
        attendees=["mailbox1125@mail.example", {"email": "drew@example.com",
                                        "name": "Drew Example"}],
        location="Phone",
        body="<p>Agenda</p>",
        is_online_meeting=True,
    )

    assert event["id"] == "evt-1"
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/me/events")
    body = captured["json_body"]
    assert body["start"] == {
        "dateTime": "2026-06-10T10:00:00", "timeZone": "America/Los_Angeles",
    }
    assert body["end"] == {
        "dateTime": "2026-06-10T10:30:00", "timeZone": "America/Los_Angeles",
    }
    # invited guests may forward the invite and bring others
    assert body["singleValueExtendedProperties"] == [{
        "id": NOT_ALLOW_FORWARD_PROP, "value": "false",
    }]
    assert body["allowNewTimeProposals"] is True
    attendees = body["attendees"]
    assert attendees[0] == {
        "emailAddress": {"address": "mailbox1125@mail.example"}, "type": "required",
    }
    assert attendees[1]["emailAddress"]["address"] == "drew@example.com"
    assert attendees[1]["emailAddress"]["name"] == "Drew Example"
    assert body["location"] == {"displayName": "Phone"}
    assert body["isOnlineMeeting"] is True
    assert body["onlineMeetingProvider"] == "teamsForBusiness"


# Gated: PATCH on an event re-notifies its attendees.
@pytest.mark.allow_send
def test_outlook_update_event_patches_only_changed_fields(tmp_path):
    """PATCH /me/events/{id} must only carry the changed keys. Reshuffling
    a meeting to a new time must NOT silently strip attendees."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        ok = json.dumps({"id": "evt-1"})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    client.update_event(
        "evt-1",
        start="2026-06-10T11:00:00",
        end="2026-06-10T11:30:00",
    )

    assert captured["method"] == "PATCH"
    assert captured["url"].endswith("/me/events/evt-1")
    # subject, attendees, location, body are all absent — only start/end.
    assert set(captured["json_body"].keys()) == {"start", "end"}


@pytest.mark.allow_send
def test_outlook_delete_event_uses_delete_verb_no_body(tmp_path):
    """delete_event must DELETE /me/events/{id} with no body and accept
    Graph's 204 No Content."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        return 204, "", b""

    client._http_request = fake_request  # type: ignore[assignment]
    result = client.delete_event("evt-1")

    assert result is None
    assert captured["method"] == "DELETE"
    assert captured["url"].endswith("/me/events/evt-1")
    assert captured["json_body"] is None


def test_outlook_find_meeting_times_round_hour_duration_no_minutes(tmp_path):
    """A 60-minute duration must serialize as PT1H, not PT1H0M — Graph
    accepts both but the canonical form keeps the request payload tidy
    and matches Outlook's own emitted form."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["json_body"] = json_body
        ok = json.dumps({"meetingTimeSuggestions": []})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    client.find_meeting_times(
        attendees=["mailbox1125@mail.example"],
        duration_minutes=60,
        time_window_start="2026-06-10T09:00:00",
        time_window_end="2026-06-10T17:00:00",
    )
    assert captured["json_body"]["meetingDuration"] == "PT1H"


def test_outlook_find_meeting_times_posts_iso_duration_and_window(tmp_path):
    """find_meeting_times must POST /me/findMeetingTimes with the duration
    as ISO 8601 (PTnH... not n minutes) and the time window in
    Graph's timeslot shape."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    captured: dict[str, Any] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        captured["method"] = method
        captured["url"] = url
        captured["json_body"] = json_body
        ok = json.dumps({"meetingTimeSuggestions": [
            {"meetingTimeSlot": {"start": {"dateTime": "2026-06-10T11:00:00"}},
             "confidence": 100.0},
        ]})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    suggestions = client.find_meeting_times(
        attendees=["mailbox1125@mail.example", "drew@example.com"],
        duration_minutes=45,
        time_window_start="2026-06-10T09:00:00",
        time_window_end="2026-06-10T17:00:00",
    )

    assert suggestions["meetingTimeSuggestions"][0]["confidence"] == 100.0
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/me/findMeetingTimes")
    body = captured["json_body"]
    assert body["meetingDuration"] == "PT0H45M"
    assert body["timeConstraint"]["timeslots"][0]["start"] == {
        "dateTime": "2026-06-10T09:00:00", "timeZone": "America/Los_Angeles",
    }
    assert body["timeConstraint"]["timeslots"][0]["end"] == {
        "dateTime": "2026-06-10T17:00:00", "timeZone": "America/Los_Angeles",
    }
    assert {a["emailAddress"]["address"] for a in body["attendees"]} == {
        "mailbox1125@mail.example", "drew@example.com",
    }


# Gated: the share step POSTs /invite, which emails the
# recipients. Transport is mocked; nothing leaves.
@pytest.mark.allow_send
def test_mirror_executes_create_upload_share_when_confirmed(tmp_path):
    """When dry_run=False the mirror function must (in order) resolve the
    drive, create the folder, upload each file, and invite recipients.
    This is the 'after Alex said confirm' code path."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    actions: list[tuple[str, str]] = []

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        actions.append((method, url))
        # /sites/{id}/drive
        if "/drive" in url and url.endswith("/drive"):
            ok = json.dumps({"id": "drive-X", "webUrl": "https://sp/"})
            return 200, ok, ok.encode()
        # User resolution
        if "/users/" in url:
            email = url.rsplit("/users/", 1)[-1]
            if email == "alex@example.com":
                ok = json.dumps({"id": "aad-alex", "displayName": "Alex"})
                return 200, ok, ok.encode()
            err = json.dumps({"error": {"code": "Request_ResourceNotFound"}})
            return 404, err, err.encode()
        # Folder creation
        if method == "POST" and "/children" in url:
            ok = json.dumps({"id": "folder-1", "name": "Acme proposal"})
            return 200, ok, ok.encode()
        # File upload
        if method == "PUT" and "/content" in url:
            ok = json.dumps({"id": "file-1", "name": "Proposal.pdf"})
            return 200, ok, ok.encode()
        # Invite
        if method == "POST" and "/invite" in url:
            ok = json.dumps({"value": [{"grantedTo": {"user": {"id": "aad-alex"}}}]})
            return 200, ok, ok.encode()
        return 500, "unexpected " + url, b"unexpected"

    client._http_request = fake_request  # type: ignore[assignment]

    plan = client.mirror_drive_folder_to_sharepoint(
        sp_site_id="site-1",
        sp_parent_id="root",
        folder_name="Acme proposal",
        files=[{"name": "Proposal.pdf", "size": 5, "content": b"hello"}],
        permission_emails=["alex@example.com", "mailbox1126@mail.example"],
        dry_run=False,
    )

    assert plan["executed"] is True
    assert plan["folder_item_id"] == "folder-1"
    assert plan["drive_id"] == "drive-X"
    assert plan["upload_count_ok"] == 1
    assert plan["upload_count_failed"] == 0

    # Verb sequence: GET drive, GET each user, POST folder, PUT file,
    # POST invite — exactly once each (no retries needed in this test).
    verbs = [m for m, _ in actions]
    assert verbs.count("POST") >= 2, "must create folder AND invite"
    assert verbs.count("PUT") == 1, "must upload the single file once"


# ---- (6) download/metadata/If-Match content replace -----------------------


def test_download_file_returns_raw_bytes(tmp_path):
    """download_file must return the undecoded bytes from the content endpoint,
    not _graph_call's text-decoded body (which corrupts Office binaries)."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    blob = bytes(range(256)) * 4  # non-UTF-8 binary

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        assert url.endswith("/items/item-1/content")
        assert (headers or {}).get("Authorization") == "Bearer at-old"
        return 200, blob.decode("latin-1"), blob

    client._http_request = fake_request  # type: ignore[assignment]
    assert client.download_file("drive-X", "item-1") == blob


def test_get_item_returns_metadata(tmp_path):
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        assert url.endswith("/drives/drive-X/items/item-1")
        ok = json.dumps({"id": "item-1", "eTag": '"{G},7"', "size": 100})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    item = client.get_item("drive-X", "item-1")
    assert item["eTag"] == '"{G},7"'


def test_update_file_content_passes_if_match(tmp_path):
    """A matching eTag replaces content; passing if_match sends the header."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    seen: dict[str, str] = {}

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        seen["method"] = method
        seen["ifmatch"] = (headers or {}).get("If-Match", "")
        ok = json.dumps({"id": "item-1", "eTag": '"{G},8"'})
        return 200, ok, ok.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    out = client.update_file_content(
        "drive-X", "item-1", b"new", if_match='"{G},7"',
    )
    assert seen["method"] == "PUT"
    assert seen["ifmatch"] == '"{G},7"'
    assert out["eTag"] == '"{G},8"'


def test_update_file_content_412_on_etag_mismatch(tmp_path):
    """A stale eTag must surface as a GraphAPIError carrying HTTP 412 so the
    caller can abort the upload without clobbering a concurrent edit."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)

    def fake_request(method, url, *, data=None, json_body=None, headers=None):
        err = json.dumps({"error": {"code": "preconditionFailed"}})
        return 412, err, err.encode()

    client._http_request = fake_request  # type: ignore[assignment]
    with pytest.raises(GraphAPIError) as exc:
        client.update_file_content(
            "drive-X", "item-1", b"new", if_match='"{G},stale"',
        )
    assert "HTTP 412" in str(exc.value)
