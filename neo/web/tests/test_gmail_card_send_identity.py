"""A Gmail card's Send reaches the provider as the person who tapped it.

Regression guard for the fail-closed identity rule (Phase I-1). The live
inventory showed ``draft_send._gmail_client <- tasks._send_task_draft`` reading
the Google token/flag files with NO person: the pre-send snapshot in
``_send_task_draft`` handed ``_gmail_client`` the draft row's stored meta, which
for most cards carries no ``_sender_email``. Under the new rule that lookup is
refused, so the card silently lost its "what actually went out" snapshot.

These tests drive the REAL routes (POST .../send and .../schedule, then the real
scheduled-send poller) with a signed-in owner and a signed-in member, a fake
Gmail client (googleapiclient ``build`` is replaced) and fake token files in a
temp credentials dir. Nothing is ever transmitted. They assert:

* every Gmail client built during a send is built from THAT person's token, for
  the snapshot read and for the send itself;
* the other person's token is never read;
* the stored-meta sender is overridden by the signed-in clicker;
* a send with no armed person is refused outright (no fallback to the owner).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

pytest.importorskip("authlib")
pytest.importorskip("googleapiclient")

from fastapi.testclient import TestClient  # noqa: E402

OWNER = "alex@example.com"
MEMBER = "harp@example.com"
JSON_H = {"accept": "application/json"}


class _Exec:
    def __init__(self, result):
        self._r = result

    def execute(self):
        return self._r


class _FakeGmail:
    """Records which credential built it and every call made on it."""

    def __init__(self, token, log):
        self.token, self.log = token, log

    def users(self):
        return self

    def drafts(self):
        return self

    def messages(self):
        return self

    def get(self, **kw):
        self.log.append((self.token, "drafts.get"))
        return _Exec({"message": {"threadId": "t1", "raw": ""}})

    def update(self, **kw):
        self.log.append((self.token, "drafts.update"))
        return _Exec({})

    def send(self, **kw):
        kind = "drafts.send" if "id" in kw.get("body", {}) else "messages.send"
        self.log.append((self.token, kind))
        return _Exec({})


class _FakeOAuth:
    def __init__(self, email):
        self.email = email

    def create_client(self, name):
        outer = self

        class _C:
            async def authorize_access_token(self, request):
                return {"userinfo": {"email": outer.email, "name": "T"}}
        return _C()


def _tok(path: Path, access: str, email: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": access, "refresh_token": "r-" + access,
        "client_id": "cid", "client_secret": "csec",
        "scope": "https://www.googleapis.com/auth/gmail.compose",
        "email": email,
    }))


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "gm.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    monkeypatch.setenv("NEO_ALLOW_ANY_BRANCH", "1")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")   # transport is faked below
    monkeypatch.delenv("ECHO_PRINCIPAL_FAILOPEN", raising=False)
    monkeypatch.delenv("NEO_PRINCIPAL_FAILOPEN", raising=False)
    # Owner (primary) = flat files; member = users/<email>/ files.
    _tok(creds / "google_altpersonal.json", "OWNER-TOKEN", OWNER)
    _tok(creds / "users" / MEMBER / "google_altpersonal.json", "MEMBER-TOKEN", MEMBER)
    _tok(creds / "users" / OWNER / "google_personal_token.json", "OWNER-PERSONAL", OWNER)
    (creds / "users" / OWNER / "google_personal_enabled.flag").write_text("1")
    _tok(creds / "users" / MEMBER / "google_personal_token.json", "MEMBER-PERSONAL", MEMBER)
    (creds / "users" / MEMBER / "google_personal_enabled.flag").write_text("1")

    log: list = []
    import googleapiclient.discovery as disc
    monkeypatch.setattr(
        disc, "build",
        lambda *a, credentials=None, **k: (
            log.append((credentials.token, "build")) or _FakeGmail(credentials.token, log)))

    import neo.web.app as app_mod
    app = app_mod.create_app()
    st = app.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(OWNER, role="super_admin"); base.set_user_role(OWNER, "super_admin")
    base.add_invited_user(MEMBER, role="member"); base.set_user_role(MEMBER, "member")
    return app, base, log


def _client(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth(email)
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def _card(base, owner, slug, *, stored_sender=None, draft_id="d1"):
    n, _ = base.get_or_create_task(
        thread_ts=f"t-{owner}-{slug}-{draft_id}", session_uuid="s", conversation_id=None,
        local_task_id=f"l-{draft_id}", user_message="mail", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner)
    meta = {"type": "email", "send_as": "user", "send_via": slug,
            "to": ["someone@example.com"], "subject": "Hi",
            "body": "Hello there.", "draft_id": "r123456"}
    if stored_sender is not None:
        meta["_sender_email"] = stored_sender
    base.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id=draft_id, draft_meta_json=json.dumps(meta), now=int(time.time()))
    return n


@pytest.mark.parametrize("slug,owner_tok,member_tok", [
    ("google_altpersonal", "OWNER-TOKEN", "MEMBER-TOKEN"),
    ("google_personal", "OWNER-PERSONAL", "MEMBER-PERSONAL"),
])
@pytest.mark.parametrize("who", ["owner", "member"])
def test_route_send_uses_the_signed_in_persons_own_account(env, slug, owner_tok, member_tok, who):
    app, base, log = env
    email, mine, theirs = ((OWNER, owner_tok, member_tok) if who == "owner"
                           else (MEMBER, member_tok, owner_tok))
    n = _card(base, email, slug)            # no _sender_email stored on the row
    c = _client(app, email)
    r = c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H)
    assert r.status_code == 200 and r.json().get("ok") is True, r.text
    assert log, "no Gmail client was ever built"
    assert {t for t, _ in log} == {mine}, log           # snapshot + send: this person only
    assert theirs not in {t for t, _ in log}
    # TWO clients: the pre-send snapshot (what the provider will really
    # transmit) and the send itself. A missing snapshot is the regression.
    assert [k for _, k in log].count("build") >= 2, log
    assert any(k == "drafts.send" for _, k in log)


def test_clicker_overrides_a_stored_sender(env):
    """A card stored with the OWNER as sender, tapped by a member in a thread
    the member can act on, goes out from the member's account only."""
    app, base, log = env
    n = _card(base, MEMBER, "google_altpersonal", stored_sender=OWNER)
    c = _client(app, MEMBER)
    r = c.post(f"/api/tasks/{n}/drafts/d1/send", headers=JSON_H)
    assert r.status_code == 200, r.text
    assert {t for t, _ in log} == {"MEMBER-TOKEN"}, log


@pytest.mark.parametrize("who", ["owner", "member"])
def test_scheduled_send_fires_as_the_person_who_scheduled_it(env, who):
    app, base, log = env
    email, mine = (OWNER, "OWNER-TOKEN") if who == "owner" else (MEMBER, "MEMBER-TOKEN")
    n = _card(base, email, "google_altpersonal")
    c = _client(app, email)
    r = c.post(f"/api/tasks/{n}/drafts/d1/schedule", headers=JSON_H,
               json={"send_at": int(time.time()) + 3600})
    assert r.status_code == 200, r.text
    assert log == []                                     # nothing sent yet
    with base._conn() as cx:                             # make it due
        cx.execute("UPDATE scheduled_draft_sends SET send_at=?", (int(time.time()) - 5,))
    from neo.web.routes import tasks as tasks_mod
    assert tasks_mod.poll_scheduled_sends(app) == 1
    assert {t for t, _ in log} == {mine}, log
    assert [k for _, k in log].count("build") >= 2, log
    assert any(k == "drafts.send" for _, k in log)


def test_an_unarmed_send_is_refused_and_never_borrows_the_owner(env):
    app, base, log = env
    n = _card(base, OWNER, "google_altpersonal", stored_sender=OWNER)
    from neo.web.routes import tasks as tasks_mod
    task = base.get_task(n)
    for who in (None, "", "echo", "unverified:someone"):
        out = tasks_mod._send_task_draft(store=base, task=task, draft_id="d1", sender_email=who)
        assert out.get("error") == "not_armed" and out.get("status") == 403, (who, out)
    assert log == []


def test_gmail_client_still_refuses_a_card_with_no_sender(env):
    """The refusal itself is unchanged: no person named, no Google files read."""
    app, base, log = env
    from neo.domain import draft_send
    with pytest.raises(draft_send.DraftSendError):
        draft_send._gmail_client({"send_via": "google_altpersonal"}, "google_altpersonal")
    assert log == []
