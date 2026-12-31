"""Personal reads answer from the VIEWER's OWN accounts — never the primary's.

GET /api/contacts/lookup uses only the viewer's own accounts, and never
caches results across users. Making the shared sources primary-only is not
enough either: every personal read — contact cards, the draft typeahead, Home's meetings widget,
RSVPs, schedule-book, Files — resolves the viewer's OWN connection through
``connections.own_token_path``. The primary is not a special case: their
legacy flat files are simply their own grant.

These tests use a REAL temporary credential vault (NEO_CREDS_DIR)
so the resolver itself is exercised, not a stub of it.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

import neo.web.routes.contacts as contacts  # noqa: E402

PRIMARY = "owner@example.com"
MEMBER = "member@example.com"
OTHER = "other@example.com"

GMAIL = "https://www.googleapis.com/auth/gmail.readonly"
DRIVE = "https://www.googleapis.com/auth/drive"
CONTACTS = "https://www.googleapis.com/auth/contacts.readonly"


@pytest.fixture(autouse=True)
def vault(monkeypatch, tmp_path):
    """An empty credential vault + a known primary for every test."""
    from neo.core import connections
    base = tmp_path / "creds"
    base.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(base))
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)
    monkeypatch.setattr(connections, "_primary", lambda: PRIMARY)
    # The app-visibility memo is process-global with a 5s TTL: a verdict
    # cached against an earlier test's DB would otherwise leak into this one.
    monkeypatch.setattr(connections, "_hidden_memo", {})
    contacts._CACHE.clear()
    yield base
    contacts._CACHE.clear()


def _put(base: Path, rel: str, scopes: list[str] | None = None) -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "a", "refresh_token": "r",
                             "client_id": "c", "client_secret": "s",
                             "scope": " ".join(scopes or [])}))
    return p


def _primary_google(base, scopes):
    return _put(base, "oauth_tokens.json", scopes)


def _own_google(base, who, scopes):
    return _put(base, f"users/{who}/google_personal_token.json", scopes)


def _primary_graph(base):
    return _put(base, "ms_graph_token.json")


def _own_graph(base, who):
    return _put(base, f"users/{who}/ms_graph_token.json")


# --- the one rule: own_token_path ------------------------------------------

def test_own_token_path_is_each_persons_own(vault):
    from neo.core import connections as c
    flat = _primary_graph(vault)
    assert c.own_token_path(PRIMARY, "ms_graph") == flat
    assert c.own_token_path(MEMBER, "ms_graph") is None       # never the flat file
    mine = _own_graph(vault, MEMBER)
    assert c.own_token_path(MEMBER, "ms_graph") == mine


def test_own_token_path_refuses_empty_requester(vault):
    from neo.core import connections as c
    _primary_graph(vault)
    # credentials_for(None) used to resolve to the primary's flat file AND call
    # it "own". Fail-closed identity removed that: nobody gets nothing.
    g = c.credentials_for(None, "ms_graph")
    assert g.source == "none" and g.token_path is None and g.deny_reason
    assert c.own_token_path(None, "ms_graph") is None
    assert c.own_token_path("", "ms_graph") is None
    assert c.own_token_path("   ", "ms_graph") is None


def test_own_token_path_requires_owner_to_be_the_requester(vault, monkeypatch):
    from neo.core import connections as c
    flat = _primary_graph(vault)
    # A grant that says "own" but belongs to nobody in particular (owner None:
    # an un-canonicalised requester riding the flat path) is not theirs.
    monkeypatch.setattr(c, "credentials_for", lambda p, a, **k: c.CredentialGrant(
        a, None, None, flat, "split", "own"))
    assert c.own_token_path(MEMBER, "ms_graph") is None


def test_own_token_path_fails_closed_on_resolver_error(vault, monkeypatch):
    from neo.core import connections as c

    def boom(*a, **k):
        raise RuntimeError("vault unreadable")
    monkeypatch.setattr(c, "credentials_for", boom)
    assert c.own_token_path(PRIMARY, "ms_graph") is None


# --- contact card: Gmail history -------------------------------------------

@pytest.fixture
def gmail_builds(monkeypatch):
    """Record which token file the Gmail client is built from."""
    from neo.domain import mail_adapters
    built: list[Path] = []

    class _Svc:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **k):
            return self

        def get(self, **k):
            return self

        def execute(self):
            return {"messages": [{"id": "m1"}], "resultSizeEstimate": 1,
                    "payload": {"headers": [{"name": "Subject", "value": "hi"}]}}

    def fake_build(tp):
        built.append(Path(tp))
        return _Svc()
    monkeypatch.setattr(mail_adapters.GmailMail, "_build", staticmethod(fake_build))
    return built


def test_gmail_history_reads_the_viewers_own_google(vault, gmail_builds):
    _primary_google(vault, [GMAIL])
    # Member with no Google of their own: disconnected, primary's never built.
    assert contacts._lookup_google("mailbox1029@mail.example", "", MEMBER) == {"status": "disconnected"}
    assert contacts._lookup_google("mailbox1029@mail.example", "", "") == {"status": "disconnected"}
    assert gmail_builds == []
    # Member connects their own: THEIR token answers.
    mine = _own_google(vault, MEMBER, [GMAIL])
    assert contacts._lookup_google("mailbox1029@mail.example", "", MEMBER)["status"] == "found"
    assert gmail_builds == [mine]
    # The primary still gets theirs.
    assert contacts._lookup_google("mailbox1029@mail.example", "", PRIMARY)["status"] == "found"
    assert gmail_builds[-1] == vault / "oauth_tokens.json"


def test_gmail_history_skips_a_google_without_gmail_scope(vault, gmail_builds):
    _own_google(vault, MEMBER, [DRIVE])
    assert contacts._lookup_google("mailbox1029@mail.example", "", MEMBER) == {"status": "disconnected"}
    assert contacts.SOURCES["google"]["connected"](MEMBER) is False
    assert gmail_builds == []


# --- contact card + typeahead: Outlook correspondents -----------------------

class _FakeGraph:
    built: list = []
    calls: list = []

    def __init__(self, token_path=None, **kw):
        self.token_path = Path(token_path) if token_path else None
        _FakeGraph.built.append(self.token_path)

    def resolve_user(self, email):
        _FakeGraph.calls.append(("resolve_user", self.token_path))
        return None

    def search_people(self, q, limit=5):
        _FakeGraph.calls.append(("search_people", self.token_path))
        return [{"name": f"people of {self.token_path}", "email": q}]

    def list_calendar_events(self, **k):
        return [{"subject": f"cal {self.token_path.parent.name if self.token_path else 'default'}",
                 "id": "e1", "start": {}, "end": {}}]

    def _graph_call(self, method, path, **k):
        _FakeGraph.calls.append(("graph_call", self.token_path, path))
        return {}

    def for_polling(self, *a, **k):
        return self


@pytest.fixture
def fake_graph(monkeypatch):
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _FakeGraph)
    _FakeGraph.built, _FakeGraph.calls = [], []
    return _FakeGraph


def _people_tokens():
    return [tp for (name, tp, *_) in _FakeGraph.calls if name == "search_people"]


def test_office365_correspondents_come_from_viewers_own_mailbox(vault, fake_graph):
    flat = _primary_graph(vault)
    assert contacts._lookup_office365("mailbox1029@mail.example", "", MEMBER) == {"status": "none"}
    assert _people_tokens() == []                         # nobody's mailbox searched
    assert ("resolve_user", None) in fake_graph.calls     # company directory still asked
    mine = _own_graph(vault, MEMBER)
    assert contacts._lookup_office365("mailbox1029@mail.example", "", MEMBER)["status"] == "found"
    assert _people_tokens() == [mine]
    contacts._lookup_office365("mailbox1029@mail.example", "", PRIMARY)
    assert _people_tokens()[-1] == flat


def test_typeahead_correspondents_come_from_viewers_own_mailbox(vault, fake_graph):
    import neo.web.routes.api as api_mod
    _primary_graph(vault)
    assert api_mod._contacts_ms_graph("ext", MEMBER) == []
    assert _people_tokens() == []
    mine = _own_graph(vault, MEMBER)
    assert api_mod._contacts_ms_graph("ext", MEMBER)
    assert _people_tokens() == [mine]


def test_typeahead_google_reads_only_the_viewers_own(vault, monkeypatch):
    import neo.web.routes.api as api_mod
    built = []
    monkeypatch.setattr("googleapiclient.discovery.build",
                        lambda *a, **k: built.append(k.get("credentials")) or (_ for _ in ()).throw(RuntimeError("stop")))
    _primary_google(vault, [CONTACTS])
    # Recorded, not raised: the reader swallows exceptions, so a raise would
    # pass vacuously.
    assert api_mod._contacts_google("ext", "") == []
    assert api_mod._contacts_google("ext", MEMBER) == []
    assert built == []
    _own_google(vault, MEMBER, [CONTACTS])
    api_mod._contacts_google("ext", MEMBER)
    assert len(built) == 1


# --- browser sessions + Salesforce: through the shared-session rule ---------

def test_browser_session_loads_as_the_viewer(monkeypatch):
    import neo.domain.contacts_browser as cb
    seen = []

    class _Cfg:
        storage_state = {"cookies": []}
        session_file = None

        @classmethod
        def load(cls, platform, user=None, account=None):
            seen.append(user)
            return cls()

    monkeypatch.setattr(cb, "_social_browser",
                        lambda: types.SimpleNamespace(SocialBrowserConfig=_Cfg))
    assert cb._load_storage_state("linkedin", None) is None
    assert seen == []  # no viewer -> never the primary's default
    assert cb._load_storage_state("linkedin", MEMBER) is not None
    assert seen == [MEMBER]


def test_salesforce_shared_token_refused_unless_shared(monkeypatch, tmp_path):
    import neo.domain.salesforce as sf
    from neo.core import connections
    flat = tmp_path / "salesforce_token.json"
    monkeypatch.setattr(sf, "_token_file", lambda: flat)
    monkeypatch.setattr(sf.SalesforceConfig, "load", classmethod(
        lambda cls, user=None, account=None: cls(access_token="t",
                                                  instance_url="https://x", token_path=flat)))

    def no_query(*a, **k):
        raise AssertionError("queried Salesforce with the shared token")
    monkeypatch.setattr(sf, "find_contact", no_query)
    monkeypatch.setattr(connections, "shared_session_denial", lambda p, a: "not shared")
    from neo.domain.app_plugins.salesforce import contacts as sf_contacts
    from neo.domain.app_plugins.salesforce import contacts_browser as cb
    monkeypatch.setattr(cb, "resolve",
                        lambda e, n, user=None: {"status": "needs_login"})
    assert sf_contacts.lookup("mailbox1029@mail.example", "", MEMBER) == {"status": "disconnected"}


# --- HTTP routes ------------------------------------------------------------

class _FakeOAuthClient:
    def __init__(self, info):
        self.info = info

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.info)}


class _FakeOAuth:
    def __init__(self, info):
        self.info = info

    def create_client(self, name):
        return _FakeOAuthClient(self.info)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "scope.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{PRIMARY},{MEMBER},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def multi_user(monkeypatch):
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    import neo.web.routes.api as api_mod
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "at", 0.0)
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "data", None)
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "who", "")


def _client_as(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": email, "name": "T"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def test_lookup_passes_viewer_and_caches_per_viewer(app, monkeypatch):
    calls = []

    def fake(email, name, viewer=""):
        calls.append(viewer)
        return {"status": "found", "profile": {"note": f"data of {viewer}"}}

    monkeypatch.setitem(contacts.SOURCES, "google",
                        {"label": "G", "connected": lambda v="": True, "lookup": fake})
    owner = _client_as(app, PRIMARY)
    r = owner.get("/api/contacts/lookup?source=google&email=mailbox1029@mail.example")
    assert r.json()["profile"]["note"] == f"data of {PRIMARY}"
    member = _client_as(app, MEMBER)
    r = member.get("/api/contacts/lookup?source=google&email=mailbox1029@mail.example")
    # A shared cache would hand the member the owner's row here.
    assert r.json()["profile"]["note"] == f"data of {MEMBER}"
    assert calls == [PRIMARY, MEMBER]


def test_sources_connected_follows_each_viewers_own_google(app, vault):
    _primary_google(vault, [GMAIL])

    def google_connected(c):
        return {s["slug"]: s["connected"]
                for s in c.get("/api/contacts/sources").json()["sources"]}["google"]
    assert google_connected(_client_as(app, PRIMARY)) is True
    assert google_connected(_client_as(app, MEMBER)) is False
    _own_google(vault, MEMBER, [GMAIL])
    assert google_connected(_client_as(app, MEMBER)) is True


def test_meetings_widget_shows_each_viewer_their_own_calendar(app, vault, fake_graph, multi_user):
    _primary_graph(vault)
    owner = _client_as(app, PRIMARY)
    member = _client_as(app, MEMBER)
    other = _client_as(app, OTHER)
    assert [m["title"] for m in owner.get("/api/meetings").json()["meetings"]] == ["cal creds"]
    # No own M365: empty + connect hint, NOT the owner's cached day.
    r = other.get("/api/meetings").json()
    assert r["meetings"] == [] and r.get("connect") == "ms_graph"
    _own_graph(vault, MEMBER)
    # Within the cache TTL — a single shared slot would serve the owner's day.
    assert [m["title"] for m in member.get("/api/meetings").json()["meetings"]] == [f"cal {MEMBER}"]


def test_rsvp_goes_out_from_the_viewers_own_calendar(app, vault, fake_graph, multi_user):
    _primary_graph(vault)
    body = {"event_id": "ev1", "response": "accept"}
    r = _client_as(app, MEMBER).post("/api/meetings/respond", json=body)
    assert r.status_code == 409 and r.json()["connect"] == "ms_graph"
    assert not [c for c in fake_graph.calls if c[0] == "graph_call"]
    mine = _own_graph(vault, MEMBER)
    assert _client_as(app, MEMBER).post("/api/meetings/respond", json=body).json()["ok"] is True
    assert [c[1] for c in fake_graph.calls if c[0] == "graph_call"] == [mine]


def test_drive_lane_is_the_viewers_own_drive(vault, monkeypatch):
    from neo.web import neo_aggregator as agg
    _primary_google(vault, [DRIVE])
    built = []

    class _Drive:
        def files(self):
            return self

        def list(self, **k):
            return self

        def execute(self):
            return {"files": [{"name": "f"}]}

    def fake_build(api, ver, credentials=None, **k):
        built.append(credentials.refresh_token)
        return _Drive()
    monkeypatch.setattr("googleapiclient.discovery.build", fake_build)
    # Unscoped and teammate-without-Google: nothing, and the primary's token
    # is never even built.
    assert agg._drive_recent_files(5) == []
    assert agg._drive_recent_files(5, viewer=MEMBER) == []
    assert built == []
    _own_google(vault, MEMBER, [DRIVE])
    assert agg._drive_recent_files(5, viewer=MEMBER) == [{"name": "f"}]
    assert agg.own_drive_token(MEMBER) == vault / f"users/{MEMBER}/google_personal_token.json"
    assert agg.own_drive_token(PRIMARY) == vault / "oauth_tokens.json"
