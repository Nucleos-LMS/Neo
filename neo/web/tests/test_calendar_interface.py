"""Mail + calendar are CAPABILITIES apps declare, not vendors routes name.

A member connected Google (google_personal,
gmail.readonly + calendar.readonly), but an isolated member turn could not read
it. The turn cannot open the DB or token files, and /api/inbox + /api/calendar
spoke only to Microsoft. Avery's ruling: no Google special-casing. Google is a
connector: it DECLARES ``mail:gmail`` + ``calendar:google_calendar``, and the
platform's interfaces resolve whichever of the requester's OWN connections
provides the capability. The routes run server-side, so a turn reaches them
with its X-Neo-Turn-Token and never touches a token.

Pins:
  * the calendar capability exists, validated against a closed vocabulary that
    matches the adapters that exist;
  * resolution is OWN-grant only (org / borrowed refused, not downgraded);
  * a person with work M365 + personal Google keeps M365 as the default and
    can pick Google with ``account=``;
  * the routes serve a google_personal grant with no provider named in them.

Mutation check (done): make ``capabilities.is_own`` ignore
``source`` and test_a_borrowed_calendar_is_refused_not_downgraded +
test_an_org_mailbox_grant_is_not_served_by_the_inbox_route fail.
No network: every provider client here is a fake.
"""
from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import sys
import tokenize
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.domain import calendar_adapters, calendars, capabilities, mail  # noqa: E402
from neo.domain import mail_adapters  # noqa: E402


# ---- fakes ---------------------------------------------------------------

class _Grant:
    def __init__(self, source, token_path="/tmp/tok.json"):
        self.source = source
        self.token_path = Path(token_path) if token_path else None
        self.requires_approval = False

    @property
    def available(self):
        return self.token_path is not None and not self.requires_approval


NONE = _Grant("none", token_path=None)


def _install_connections(monkeypatch, answers, accounts=None):
    """answers: {slug: grant} or {(slug, account): grant}."""
    def credentials_for(person, slug, **kw):
        acct = kw.get("account")
        return answers.get((slug, acct) if acct else slug, NONE)

    ns = {"credentials_for": credentials_for}
    if accounts is not None:
        ns["list_accounts"] = lambda user, slug: accounts.get(slug, [])
    mod = types.SimpleNamespace(**ns)
    monkeypatch.setitem(sys.modules, "neo.core.connections", mod)
    import neo.core
    monkeypatch.setattr(neo.core, "connections", mod, raising=False)
    return mod


@pytest.fixture(autouse=True)
def _no_records(monkeypatch):
    """Only the shipped registry rows declare providers here (no DB)."""
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "list_specs", lambda: [])


class _Chain:
    """googleapiclient-shaped fake: svc.users().messages().get(...).execute().
    ``handlers`` maps the dotted call path to fn(**kwargs) -> response."""

    def __init__(self, handlers, path="", calls=None):
        self._h, self._path = handlers, path
        self.calls = calls if calls is not None else []

    def __getattr__(self, name):
        path = f"{self._path}.{name}" if self._path else name

        def call(*a, **kw):
            nxt = _Chain(self._h, path, self.calls)
            nxt._kw = kw
            return nxt
        return call

    def execute(self):
        self.calls.append((self._path, self._kw))
        return self._h[self._path](**self._kw)


def _gmail_raw(mid, subject="Hello", frm="Pat Doe <pat@example.org>",
               labels=("INBOX", "UNREAD")):
    import base64
    return {
        "id": mid, "threadId": f"t-{mid}", "snippet": "snip " + mid,
        "internalDate": "1764720000000", "labelIds": list(labels),
        "payload": {"mimeType": "multipart/alternative", "headers": [
            {"name": "Subject", "value": subject},
            {"name": "From", "value": frm},
            {"name": "To", "value": "owner.personal@example.com"},
            {"name": "Date", "value": "Wed, 03 Dec 2025 00:00:00 +0000"}],
            "parts": [{"mimeType": "text/plain", "body": {
                "data": base64.urlsafe_b64encode(b"plain body").decode()}}]},
    }


def _gmail_service():
    return _Chain({
        "users.messages.list": lambda **kw: {"messages": [{"id": "m1"}, {"id": "m2"}]},
        "users.messages.get": lambda **kw: _gmail_raw(kw["id"]),
    })


def _gcal_service():
    return _Chain({
        "events.list": lambda **kw: {"items": [
            {"id": "e1", "summary": "Dentist", "status": "confirmed",
             "start": {"dateTime": "2026-12-04T18:00:00Z"},
             "end": {"dateTime": "2026-12-04T19:00:00Z"},
             "htmlLink": "https://calendar.example/e1"},
            {"id": "e2", "summary": "Gone", "status": "cancelled",
             "start": {"dateTime": "2026-12-04T20:00:00Z"},
             "end": {"dateTime": "2026-12-04T21:00:00Z"}},
            {"id": "e3", "summary": "Holiday", "status": "confirmed",
             "start": {"date": "2026-12-05"}, "end": {"date": "2026-12-06"}},
        ]},
        "freebusy.query": lambda **kw: {"calendars": {
            "casey@example.org": {"busy": [
                {"start": "2026-12-04T17:00:00Z", "end": "2026-12-04T17:30:00Z"}]}}},
    })


# ---- the declaration vocabulary -----------------------------------------

def test_calendar_is_a_declared_capability_with_a_closed_vocabulary():
    from neo.domain import org_apps
    assert set(org_apps.PROVIDES["calendar"]) == set(calendars.CALENDAR_PROTOCOLS)
    assert set(calendars.CALENDAR_PROTOCOLS) == set(calendar_adapters._ADAPTERS)


@pytest.mark.parametrize("provides,ok", [
    (["calendar:google_calendar"], True),
    (["calendar:microsoft_graph", "mail:gmail"], True),
    (["calendar"], False),
    (["calendar:carrier_pigeon"], False),
    (["calendar:gmail"], False),          # a mail protocol is not a calendar one
])
def test_a_record_may_declare_calendar_without_code(provides, ok):
    from neo.domain import org_apps
    errs = [e for e in org_apps.validate_spec({
        "slug": "acme_cal", "display_name": "Acme", "kind": "api_key",
        "identity_mode": "personal", "provides": provides}) if "provides" in e]
    assert (not errs) is ok, errs


def test_the_connectors_declare_what_they_provide():
    from neo.core import integrations_registry as reg
    rows = {i.slug: i for i in reg.REGISTRY}
    assert {"mail:gmail", "calendar:google_calendar"} <= set(rows["google_personal"].provides)
    assert {"mail:microsoft_graph", "calendar:microsoft_graph"} <= set(rows["ms_graph"].provides)
    assert "google_personal" in mail.providers()
    assert "google_personal" in calendars.providers()
    assert "ms_graph" in calendars.providers()


def test_runtime_records_can_provide_a_calendar(monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "list_specs", lambda: [
        {"slug": "acme_cal", "identity_mode": "org",
         "provides": ["calendar:google_calendar"]},
        {"slug": "mail_only", "provides": ["mail:gmail"]}])
    found = dict(calendars._declared_providers())
    assert found["acme_cal"] == "google_calendar"
    assert "mail_only" not in found


@pytest.mark.parametrize("module", ["calendars.py", "capabilities.py"])
def test_the_interfaces_name_no_vendor(module):
    src = (ROOT / "neo" / "domain" / module).read_text()
    code = " ".join(
        t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
        if t.type not in (tokenize.STRING, tokenize.COMMENT))
    assert "ms_graph" not in code and "google" not in code.lower()


def test_the_routes_name_no_vendor():
    """Avery's ruling, as a test: the inbox/calendar routes resolve through
    the interfaces and never branch on a Google (or Microsoft) app."""
    from neo.web.routes import api
    for fn in (api._source_inbox, api._own_mailbox, api.api_inbox_message,
               api._inbox_move, api.api_mail_search, api.api_mail_accounts,
               api.api_calendar, api.api_calendar_accounts,
               api.api_availability):
        src = inspect.getsource(fn)
        code = " ".join(
            t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
            if t.type not in (tokenize.STRING, tokenize.COMMENT))
        assert "google" not in code.lower(), fn.__name__
        assert "gmail" not in code.lower(), fn.__name__


# ---- whose calendar ------------------------------------------------------

def test_a_person_gets_their_own_google_calendar(monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("own")})
    cal = calendars.for_user("owner.personal@example.com")
    assert isinstance(cal, calendar_adapters.GoogleCalendar)
    assert cal.slug == "google_personal" and cal.key == "google_personal"


def test_a_borrowed_calendar_is_refused_not_downgraded(monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("org"),
                                       "ms_graph": _Grant("org")})
    with pytest.raises(calendars.NoCalendarAccount) as e:
        calendars.for_user("member@example.com")
    assert "ms_graph" in e.value.connect_slugs
    assert calendars.accounts_for("member@example.com") == []


def test_an_approval_pending_grant_is_not_a_calendar(monkeypatch):
    g = _Grant("own")
    g.requires_approval = True
    _install_connections(monkeypatch, {"google_personal": g})
    assert not calendars.has_account("member@example.com")


def test_work_account_stays_default_personal_is_selectable(monkeypatch):
    """Connecting a personal Google must not move an M365 user's default."""
    _install_connections(monkeypatch, {"google_personal": _Grant("own"),
                                       "ms_graph": _Grant("own")})
    assert calendars.for_user("owner@example.com").slug == "ms_graph"
    assert mail.for_user("owner@example.com").slug == "ms_graph"
    assert calendars.for_user("owner@example.com", "google_personal").slug == "google_personal"
    assert mail.for_user("owner@example.com", "google_personal").protocol == "gmail"
    assert [a.slug for a in calendars.accounts_for("owner@example.com")] == [
        "ms_graph", "google_personal"]


def test_an_unknown_selector_is_refused_never_another_account(monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("own")})
    with pytest.raises(calendars.NoCalendarAccount):
        calendars.for_user("x@example.com", "ms_graph")
    with pytest.raises(mail.NoMailAccount):
        mail.for_user("x@example.com", "someone-else@example.com")


def test_named_accounts_are_own_checked_and_selectable(monkeypatch):
    _install_connections(
        monkeypatch,
        {"google_personal": _Grant("own", "/tmp/a.json"),
         ("google_personal", "work"): _Grant("own", "/tmp/b.json"),
         ("google_personal", "theirs"): _Grant("org", "/tmp/c.json")},
        accounts={"google_personal": [
            {"account": None, "label": "me@gmail.example"},
            {"account": "work", "label": "me@work.example"},
            {"account": "theirs", "label": "boss@work.example"}]})
    keys = [a.key for a in calendars.accounts_for("me@gmail.example")]
    assert keys == ["google_personal", "google_personal:work"]
    picked = calendars.for_user("me@gmail.example", "me@work.example")
    assert picked.key == "google_personal:work"
    with pytest.raises(calendars.NoCalendarAccount):
        calendars.for_user("me@gmail.example", "google_personal:theirs")


# ---- adapters ------------------------------------------------------------

def test_google_calendar_adapter_normalizes_events_and_free_busy():
    cal = calendar_adapters.GoogleCalendar(slug="google_personal",
                                           service=_gcal_service())
    evs = cal.list_events("2026-12-04T00:00:00", "2026-12-07T00:00:00",
                          "America/Los_Angeles")
    assert [e.subject for e in evs] == ["Dentist", "Holiday"]   # cancelled dropped
    assert evs[0].start == "2026-12-04T10:00:00"                # wall clock, PT
    assert evs[0].local_label == "Fri Dec 4, 10:00 AM - 11:00 AM PST"
    assert evs[1].all_day is True
    # A naive bound is pinned to the asked zone, not read as UTC.
    kw = cal.service.calls[0][1]
    assert kw["timeMin"].endswith("-08:00") and kw["calendarId"] == "primary"
    busy = cal.free_busy(["casey@example.org"], "2026-12-04T00:00:00",
                         "2026-12-05T00:00:00", "America/Los_Angeles")
    assert busy == {"casey@example.org": [
        {"start": "2026-12-04T09:00:00", "end": "2026-12-04T09:30:00",
         "status": "busy"}]}


def test_gmail_adapter_lists_and_normalizes():
    m = mail_adapters.GmailMail(slug="google_personal", service=_gmail_service())
    msgs = m.inbox(top=10)
    assert [x.id for x in msgs] == ["m1", "m2"]
    assert msgs[0].sender == "pat@example.org" and msgs[0].sender_name == "Pat Doe"
    assert msgs[0].unread is True and msgs[0].received_at == "2025-12-03T00:00:00Z"
    assert msgs[0].body == "plain body" and msgs[0].body_type == "text"


def test_gmail_drafts_need_the_compose_scope(tmp_path):
    """A gmail.readonly connection says what to reconnect with instead of a
    403 mid-turn — and there is still no send path besides send_draft."""
    tok = tmp_path / "google_personal_token.json"
    tok.write_text(json.dumps({"scope": "https://www.googleapis.com/auth/gmail.readonly "
                                        "https://www.googleapis.com/auth/calendar.readonly"}))
    m = mail_adapters.GmailMail(slug="google_personal", token_path=tok,
                                service=_gmail_service())
    with pytest.raises(mail.MailNotSupported, match="compose"):
        m.create_draft(to=["a@example.org"], subject="s", body="b")
    with pytest.raises(mail.MailNotSupported):
        m.update_draft("d1", body="x")
    with pytest.raises(mail.MailNotSupported):
        m.archive("m1")
    assert [x.id for x in m.search("from:pat")] == ["m1", "m2"]   # reads still work


# ---- routes (what an isolated turn calls with its turn token) ------------

@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.delenv("VULCAN_DISABLE_INBOX_POLL", raising=False)
    import neo.web.routes.api as mod
    monkeypatch.setattr(mod, "_INBOX_CACHE", {})
    monkeypatch.setattr(mod, "_INBOX_FAILED", {})
    who = {"email": "owner.personal@example.com"}
    monkeypatch.setattr(mod, "_user_from_session", lambda r: dict(who))
    monkeypatch.setattr(mod, "_scope", lambda r: who["email"])

    def no_primary(*a, **k):
        raise AssertionError("a default/primary client was reached")
    monkeypatch.setattr(mod, "_scoped_graph_client", no_primary)
    monkeypatch.setattr(mail_adapters.GmailMail, "service",
                        property(lambda self: _gmail_service()))
    monkeypatch.setattr(calendar_adapters.GoogleCalendar, "service",
                        property(lambda self: _gcal_service()))
    return mod


def _json(resp):
    return resp.status_code, json.loads(resp.body)


def test_the_inbox_route_serves_a_google_grant(api, monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("own")})
    payload, _h = asyncio.run(api._source_inbox(object()))
    assert payload["connected"] is True
    assert payload["account"] == "google_personal" and payload["provider"] == "gmail"
    assert [m["id"] for m in payload["messages"]] == ["m1", "m2"]
    assert payload["messages"][0]["from_email"] == "pat@example.org"


def test_an_org_mailbox_grant_is_not_served_by_the_inbox_route(api, monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("org"),
                                       "ms_graph": _Grant("org")})
    payload, _h = asyncio.run(api._source_inbox(object()))
    assert payload == {"connected": False, "messages": []}


def test_message_search_and_accounts_routes(api, monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("own")})
    code, body = _json(asyncio.run(api.api_inbox_message("m1", object())))
    assert code == 200 and body["body_text"] == "plain body"
    assert body["provider"] == "gmail"
    code, body = _json(asyncio.run(api.api_mail_search(object(), q="from:pat")))
    assert code == 200 and [m["id"] for m in body["messages"]] == ["m1", "m2"]
    code, body = _json(asyncio.run(api.api_mail_search(object(), q="x",
                                                       account="ms_graph")))
    assert code == 404 and body["error"] == "not_connected"
    code, body = _json(asyncio.run(api.api_mail_accounts(object())))
    assert [a["key"] for a in body["accounts"]] == ["google_personal"]


def test_the_calendar_route_serves_a_google_grant(api, monkeypatch):
    _install_connections(monkeypatch, {"google_personal": _Grant("own")})
    code, body = _json(api.api_calendar(object(), start="2026-12-04T00:00:00",
                                        end="2026-12-07T00:00:00"))
    assert code == 200, body
    assert body["provider"] == "google_calendar"
    assert [e["subject"] for e in body["events"]] == ["Dentist", "Holiday"]
    code, body = _json(api.api_calendar_accounts(object()))
    assert [a["key"] for a in body["accounts"]] == ["google_personal"]


def test_no_calendar_is_409_with_what_to_connect(api, monkeypatch):
    _install_connections(monkeypatch, {})
    code, body = _json(api.api_calendar(object(), start="2026-12-04T00:00:00",
                                        end="2026-12-07T00:00:00"))
    assert code == 409 and body["error"] == "calendar_not_connected"
    assert "google_personal" in body["connect"] and "ms_graph" in body["connect"]
