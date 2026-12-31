"""PER-USER Google connect (slug ``google_personal``).

Every other Google connect target is an ORG slot: one flat credential file
the whole deployment shares. This one lands in the CONSENTING USER's own
namespace, so a teammate can connect their own Google without touching (or
being able to read) anyone else's.

What must not regress:
  - the target exists, is marked per_user, and asks for REAL API scopes
    (the bug being fixed is a token with login scopes only)
  - the callback writes to users/<email>/... and flips the per-user flag,
    never the flat creds dir
  - two people connecting do NOT collide
  - the namespace is pinned at handshake START, so a session that changes
    mid-flow cannot redirect someone else's token into your vault
  - the registry row is per_user_only (reads resolve per-user for EVERYONE,
    primary included) and renders as a connectable row for a non-primary
    viewer on /app/integrations
  - runtime resolution hands each person their OWN token and nobody else's
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.routes import auth as auth_routes  # noqa: E402

SLUG = "google_personal"
KAI = "kai.example@example.com"
ALEX = "alex@example.com"


@pytest.fixture()
def creds(tmp_path, monkeypatch):
    """Isolated credentials dir — connections._base() reads the registry's
    creds_dir(), which honors this override, so token_path/flag_path land here."""
    d = tmp_path / "credentials"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "web-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "web-client-secret")
    return d


def _token(**over):
    t = {
        "access_token": "at-123",
        "refresh_token": "rt-456",
        "token_type": "Bearer",
        "expires_in": 3600,
        "userinfo": {"email": "person14@example.com"},
    }
    t.update(over)
    return t


def _connect(request, connect_state, token):
    return asyncio.run(
        auth_routes._handle_google_connect(request, connect_state, token)
    )


class _RoleStore:
    """The users table the ORG-slot gate reads (via workspace_guard).

    Only ever consulted on an org target; the per-user flow never reaches it.
    """

    ROLES = {ALEX: "super_admin", KAI: "member"}

    def get_user(self, email):
        role = self.ROLES.get((email or "").strip().lower())
        return {"email": email, "role": role} if role else None


def _request(email, store=None):
    """A stand-in Request.

    ``app.state.store`` is NOT decoration. ``_connect_requester_may_use_org_slot``
    reads it, and a request object without that attribute raises inside the
    gate's try block, which fails CLOSED — so a fixture that omits it turns
    "a member is refused" into "EVERYONE is refused". That still satisfies a
    test which only asserts the refusal path, and covers nothing. (It did:
    the org test below passed for three weeks purely because multi-user was
    off in CI, and would have passed for the wrong reason if it weren't.)
    """
    return SimpleNamespace(
        scope={"neo.connect_confirmed": True}, session={"user": {"email": email}},
        app=SimpleNamespace(state=SimpleNamespace(store=store or _RoleStore())),
    )


@pytest.fixture()
def multi_user(monkeypatch):
    """Run the gate the way PROD runs it.

    ``_connect_requester_may_use_org_slot`` returns True on its first line
    when ``multi_user_enabled()`` is false, so an org-slot test without this
    fixture never executes the check it is named for.
    """
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")


# --- the target itself ------------------------------------------------------

def test_target_is_per_user_and_asks_for_real_api_scopes():
    cfg = auth_routes.GOOGLE_CONNECT_TARGETS[SLUG]
    assert cfg["per_user"] is True
    # The whole point: NOT a login-only token.
    scopes = " ".join(cfg["scopes"])
    for needed in ("gmail.readonly", "calendar.events", "drive.readonly"):
        assert needed in scopes
    # No account guard — any Google address the person consents with is theirs.
    assert "expected_account" not in cfg


def test_scope_narrowing_picks_only_requested_families():
    cfg = auth_routes.GOOGLE_CONNECT_TARGETS[SLUG]
    picked = auth_routes._google_personal_scopes(cfg, "calendar,gmail_read")
    assert "https://www.googleapis.com/auth/calendar.events" in picked
    assert "https://www.googleapis.com/auth/gmail.readonly" in picked
    # not asked for → not requested
    assert "https://www.googleapis.com/auth/drive.readonly" not in picked
    assert "https://www.googleapis.com/auth/gmail.compose" not in picked
    # the email claim always rides along; the callback labels the row with it
    assert "openid" in picked and "email" in picked


@pytest.mark.parametrize("selection", [None, "", "   ", "nonsense,bogus"])
def test_unusable_scope_selection_falls_back_to_full_menu(selection):
    """An empty or unrecognized ?scopes= must NOT silently degrade to a
    login-only token — that useless artifact is the bug being fixed."""
    cfg = auth_routes.GOOGLE_CONNECT_TARGETS[SLUG]
    assert auth_routes._google_personal_scopes(cfg, selection) == list(cfg["scopes"])


# --- persistence ------------------------------------------------------------

def test_callback_writes_to_the_requesters_namespace(creds):
    resp = _connect(_request(KAI), {"slug": SLUG, "user": KAI}, _token())
    assert resp.status_code == 200

    target = creds / "users" / KAI / "google_personal_token.json"
    assert target.exists(), "token must land in the requester's own namespace"
    # and NOT in the shared flat creds dir
    assert not (creds / "google_personal_token.json").exists()

    blob = json.loads(target.read_text())
    assert blob["access_token"] == "at-123"
    assert blob["refresh_token"] == "rt-456"
    # refreshable shape: the web client that minted it + the token endpoint,
    # so both the dashboard Refresh and a runtime Credentials() build work.
    assert blob["client_id"] == "web-client-id"
    assert blob["client_secret"] == "web-client-secret"
    assert blob["token_uri"] == "https://oauth2.googleapis.com/token"
    # the Google address that consented may differ from the Neo login
    assert blob["account"] == "person14@example.com"
    assert blob["owner"] == KAI
    # per-user enable flag, same namespace (not the flat one)
    assert (creds / "users" / KAI / "google_personal_enabled.flag").exists()
    assert not (creds / "google_personal_enabled.flag").exists()


def test_two_people_do_not_collide(creds):
    _connect(_request(KAI), {"slug": SLUG, "user": KAI},
             _token(access_token="kai-at"))
    _connect(_request(ALEX), {"slug": SLUG, "user": ALEX},
             _token(access_token="alex-at",
                    userinfo={"email": "alex.personal@example.net"}))

    kai = json.loads(
        (creds / "users" / KAI / "google_personal_token.json").read_text())
    alex = json.loads(
        (creds / "users" / ALEX / "google_personal_token.json").read_text())
    assert kai["access_token"] == "kai-at"
    # The PRIMARY user is per-user too (per_user_only) — Alex connecting must
    # not land on a flat file, and must not overwrite Kai.
    assert alex["access_token"] == "alex-at"


def test_namespace_is_pinned_at_handshake_start(creds):
    """The connect state carries WHOSE connect this is. If the live session
    has drifted to someone else by callback time, the token still belongs to
    the person who started it — never the current cookie."""
    _connect(_request(ALEX), {"slug": SLUG, "user": KAI}, _token())
    assert (creds / "users" / KAI / "google_personal_token.json").exists()
    assert not (creds / "users" / ALEX / "google_personal_token.json").exists()


def test_missing_refresh_token_is_refused(creds):
    resp = _connect(_request(KAI), {"slug": SLUG, "user": KAI},
                    _token(refresh_token=None))
    assert resp.status_code == 400
    assert not (creds / "users" / KAI / "google_personal_token.json").exists()


def test_org_targets_still_write_the_flat_file(creds, multi_user):
    """Regression belt: the per-user branch must not change the org slots.

    Multi-user ON and Alex seated as super_admin, so the write CLEARS the
    org-slot gate rather than skipping over it.
    """
    resp = _connect(
        _request(ALEX), {"slug": "google_youtube"},
        _token(userinfo={"email": "media@example.com"}),
    )
    assert resp.status_code == 200
    assert (creds / "oauth_tokens_youtube.json").exists()
    assert not (creds / "users").exists()


def test_a_member_cannot_repoint_an_org_slot(creds, multi_user):
    """The other half of the same gate, which nothing covered.

    A member finishing an org handshake must be refused AT THE WRITE — the
    start-time check is a courtesy, this is the line that protects the
    credential — and must leave no file behind.
    """
    resp = _connect(
        _request(KAI), {"slug": "google_youtube", "user": KAI},
        _token(userinfo={"email": "media@example.com"}),
    )
    assert resp.status_code == 400
    assert not (creds / "oauth_tokens_youtube.json").exists()


def test_an_unreadable_store_refuses_the_org_write(creds, multi_user):
    """Fail CLOSED: a store that will not answer is not a yes."""

    class _Boom:
        def get_user(self, email):
            raise RuntimeError("db down")

    resp = _connect(
        _request(ALEX, store=_Boom()), {"slug": "google_youtube"},
        _token(userinfo={"email": "media@example.com"}),
    )
    assert resp.status_code == 400
    assert not (creds / "oauth_tokens_youtube.json").exists()


# --- registry / surface -----------------------------------------------------

def test_registry_row_is_per_user_only_for_everyone(creds):
    from neo.core import integrations_registry as reg
    from neo.core import connections

    integ = reg.get_integration(SLUG)
    assert integ is not None
    assert integ.per_user_only is True
    assert integ.identity_mode == "personal"
    assert integ.start_route == f"/auth/google/connect/{SLUG}"
    assert "connect" in integ.actions
    # Reads resolve per-user for EVERYONE — including the primary, who has no
    # flat file for this slug by construction.
    for who in (KAI, ALEX):
        assert connections.token_path(who, SLUG) == (
            creds / "users" / who / "google_personal_token.json"
        )


def test_row_survives_the_non_primary_generalization(creds):
    """/api/integrations rewrites rows for a non-primary viewer and DROPS any
    unconnected row whose catalog app it has already seen (so the primary's
    extra Google slots stay invisible). The per-user row must not be the one
    that gets dropped — it is the only Google row a teammate can act on."""
    from neo.web import app_catalog

    assert app_catalog.SLUG_TO_APP[SLUG] == SLUG, (
        "google_personal must be its own catalog app, else the dedup pass "
        "hides it behind the primary's google_* rows"
    )
    assert SLUG in app_catalog.APPS
    google_rows = [s for s, a in app_catalog.SLUG_TO_APP.items() if a == "google"]
    assert SLUG not in google_rows


def test_non_primary_viewer_gets_a_connectable_row(creds):
    """End-to-end on the real registry walk /api/integrations uses: a
    teammate with no connections at all must still SEE the row, as
    disconnected, with a Connect affordance pointing at the per-user flow.
    (The SPA renders Connect when actions includes 'connect' AND start_route
    is set.)"""
    from neo.core import integrations_registry as reg

    payload = reg.list_groups(KAI)
    row = next(r for r in payload["rows"] if r["slug"] == SLUG)
    assert row["status"] == "disconnected"
    assert "connect" in row["actions"]
    assert row["start_route"] == f"/auth/google/connect/{SLUG}"

    # ...and flips to connected once they actually connect.
    _connect(_request(KAI), {"slug": SLUG, "user": KAI}, _token())
    row = next(r for r in reg.list_groups(KAI)["rows"] if r["slug"] == SLUG)
    assert row["status"] == "connected"
    # Kai connecting must not make it look connected for anyone else.
    other = next(
        r for r in reg.list_groups("dana@example.com")["rows"] if r["slug"] == SLUG
    )
    assert other["status"] == "disconnected"


def test_runtime_resolution_hands_each_person_their_own(creds):
    from neo.core import connections

    _connect(_request(KAI), {"slug": SLUG, "user": KAI},
             _token(access_token="kai-at"))

    grant = connections.credentials_for(KAI, SLUG)
    assert grant.source == "own"
    assert grant.token_path == (
        creds / "users" / KAI / "google_personal_token.json"
    )

    # personal identity_mode: someone WITHOUT their own connection gets
    # nothing — never a borrow of Kai's Google.
    other = connections.credentials_for("dana@example.com", SLUG)
    assert other.source == "none"
    assert other.token_path is None


# --- the first runtime consumer --------------------------------------------

def test_contacts_typeahead_prefers_the_persons_own_google(creds, monkeypatch):
    """A connection nothing reads is not a feature. The contacts typeahead is
    the consumer that already resolves Google per-user; it must reach for the
    person's OWN ``google_personal`` token before the primary's legacy one,
    or Kai connects his account and the one place it would show up keeps
    using Alex's."""
    from neo.web.routes import api as api_routes

    _connect(_request(KAI), {"slug": SLUG, "user": KAI},
             _token(scope="openid email https://www.googleapis.com/auth/"
                          "contacts.readonly"))

    used: dict = {}

    class _FakeCreds:
        def __init__(self, **kw):
            used.update(kw)

    monkeypatch.setitem(
        sys.modules, "google.oauth2.credentials",
        SimpleNamespace(Credentials=_FakeCreds),
    )
    monkeypatch.setitem(
        sys.modules, "googleapiclient.discovery",
        SimpleNamespace(build=lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("no network in tests"))),
    )

    # Returns [] because the API build is stubbed out — what we assert is
    # WHICH token it loaded on the way there.
    assert api_routes._contacts_google("ca", KAI) == []
    assert used.get("token") == "at-123", (
        "contacts must build credentials from the requester's own per-user "
        "google_personal token"
    )


def test_contacts_source_registry_includes_the_per_user_row(creds):
    """Settings renders a toggle per _CONTACT_SOURCES key intersected with
    connected apps — absent here, someone whose only Google is their own
    could never switch it on."""
    from neo.web.routes import api as api_routes

    assert SLUG in api_routes._CONTACT_SOURCES


# --- the table's own invariant -----------------------

def test_google_connect_targets_have_registry_rows(creds):
    """Every connect target must be a slug the registry knows.

    ``_persist_google_connect_token`` resolves the destination file from the
    registry row (``integ.token_file``) and raises RuntimeError when there is
    no row. That raise lands at the END of the handshake -- the person has
    already signed in and granted Google the scopes by then, so the failure
    costs a real consent and leaves nothing connected.

    "google_contacts" sat in this table for weeks with no row at all: a
    connect flow that could only ever fail. Contacts is now a ``?scopes=``
    narrowing on google_personal instead.
    """
    from neo.core import integrations_registry as reg

    for slug, cfg in auth_routes.GOOGLE_CONNECT_TARGETS.items():
        integ = reg.get_integration(slug)
        assert integ is not None, (
            f"connect target {slug!r} has no integrations_registry row; "
            "the callback would raise after Google already granted consent"
        )
        if not cfg.get("per_user"):
            assert integ.token_file, (
                f"connect target {slug!r} is org-level, so the callback "
                "persists to integ.token_file -- which is empty"
            )


def test_contacts_is_a_scope_on_google_personal_not_a_slug():
    """The fold, both halves of it.

    Deleting the target without carrying ``contacts.other.readonly`` across
    would quietly drop the typeahead's PRIMARY source: _contacts_google calls
    otherContacts.search (prior correspondents) before searchContacts (saved
    contacts), and that endpoint 403s without its own scope.
    """
    assert "google_contacts" not in auth_routes.GOOGLE_CONNECT_TARGETS

    cfg = auth_routes.GOOGLE_CONNECT_TARGETS[SLUG]
    both = (
        "https://www.googleapis.com/auth/contacts.readonly",
        "https://www.googleapis.com/auth/contacts.other.readonly",
    )
    # reachable by default...
    for scope in both:
        assert scope in cfg["scopes"]
    # ...and by the narrowed ask a CONNECT_CARD would link to.
    picked = auth_routes._google_personal_scopes(cfg, "contacts")
    for scope in both:
        assert scope in picked
    # narrowing still means narrow
    assert "https://www.googleapis.com/auth/gmail.readonly" not in picked


def test_contacts_scope_satisfies_the_typeahead_gate():
    """_contacts_google reads the token's own ``scope`` string and returns []
    unless it mentions contacts. Whatever we request here has to clear that
    gate, or connecting succeeds and the typeahead stays empty anyway."""
    cfg = auth_routes.GOOGLE_CONNECT_TARGETS[SLUG]
    granted = auth_routes._google_personal_scopes(cfg, "contacts")
    assert any("contacts" in sc for sc in granted)


@pytest.mark.parametrize("said", [False, "false"])
def test_an_address_google_has_not_confirmed_is_not_connected(creds, said):
    """Anybody can make a Google account in somebody else's address."""
    resp = _connect(_request(KAI), {"slug": SLUG, "user": KAI},
                    _token(userinfo={"email": "person14@example.com",
                                     "email_verified": said}))
    assert resp.status_code == 400
    assert not (creds / "users" / KAI / "google_personal_token.json").exists()
