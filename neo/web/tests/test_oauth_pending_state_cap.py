"""Pending sign-in markers must not pile up in the session cookie.

Every ``/auth/<provider>/login`` and ``/auth/google/connect/<slug>`` start
adds an Authlib ``_state_<provider>_<state>`` marker (~128 bytes on the wire)
to ``vulcan_session``. Authlib only evicts at 10, so repeated Connect clicks
grew the 302 past the header budget (nginx 4 KB buffer).
Each start now keeps only the newest ``PENDING_KEEP`` markers per provider.

What must still hold: the newest attempt completes, two tabs both complete, a
forged / unknown / reused state is refused, other session data survives, and
an evicted attempt fails with a clear "start again" (never as another account).
"""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, quote, urlparse

import pytest

# Fixtures and helpers shared with the header-budget tests.
from neo.web.tests.test_response_header_budget import (  # noqa: F401
    HEADER_BUDGET, MEMBER, PRIMARY, ROSTER, _heavy_session, _offline_metadata,
    _sign_in, _wire_bytes, app, client, env,
)
from neo.web import oauth_state
from neo.web.tests.press_connect import agree  # noqa: E402

KEEP = getattr(oauth_state, "PENDING_KEEP", 3)


def _session(client) -> dict:
    raw = client.cookies.get("vulcan_session").split(".")[0]
    return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))


def _markers(client, provider: str) -> list[str]:
    return [k for k in _session(client) if k.startswith(f"_state_{provider}_")]


def _state_of(resp) -> str:
    return parse_qs(urlparse(resp.headers["location"]).query)["state"][0]


@pytest.fixture
def connect(client, app, monkeypatch):
    """A signed-in member, offline Google metadata, a faked token exchange and
    a recorder for what would have been written."""
    from neo.web.routes import auth as auth_routes
    _sign_in(client, app, MEMBER)
    _offline_metadata(app.state.oauth)
    saved: list[tuple] = []
    monkeypatch.setattr(auth_routes, "_persist_google_personal_token",
                        lambda slug, token, email, owner: saved.append((slug, email, owner)))
    monkeypatch.setattr(auth_routes, "_persist_google_connect_token",
                        lambda slug, token, email: saved.append((slug, email, None)))
    monkeypatch.setattr(auth_routes, "_connect_requester_may_use_org_slot",
                        lambda request, email: True)
    goog = app.state.oauth.create_client("google")

    async def fake_fetch(**kw):
        return {"access_token": "at", "refresh_token": "rt", "token_type": "Bearer",
                "userinfo": {"email": MEMBER}}
    monkeypatch.setattr(goog, "fetch_access_token", fake_fetch)
    return saved


def _start(client, slug="google_personal", **q):
    qs = ("?" + "&".join(f"{k}={quote(v)}" for k, v in q.items())) if q else ""
    r = client.get(f"/auth/google/connect/{slug}{qs}", follow_redirects=False)
    assert r.status_code == 302, r.text[:200]
    return _state_of(r), r


def _finish(client, state):
    return agree(client, f"/auth/google/callback?code=c&state={state}", asked=False)


# --- the growth itself ------------------------------------------------------

def test_google_connect_retries_do_not_grow_the_cookie(client, app, connect):
    _heavy_session(client, app)
    sizes = {}
    for i in range(1, 11):
        _s, r = _start(client)
        sizes[i] = _wire_bytes(r)
    assert len(_markers(client, "google")) <= KEEP, _markers(client, "google")
    # flat once the cap is reached (state tokens differ by a few bytes)
    assert max(sizes[KEEP:].values() if False else [sizes[i] for i in range(KEEP, 11)]) - min(
        sizes[i] for i in range(KEEP, 11)) < 32, sizes
    assert sizes[10] < HEADER_BUDGET


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_login_retries_do_not_grow_the_cookie(client, app, provider):
    _offline_metadata(app.state.oauth)
    for _ in range(10):
        r = client.get(f"/auth/{provider}/login?interactive=1", follow_redirects=False)
        assert r.status_code == 302
    assert len(_markers(client, provider)) <= KEEP


def test_providers_are_trimmed_independently(client, app):
    _offline_metadata(app.state.oauth)
    client.get("/auth/microsoft/login?interactive=1", follow_redirects=False)
    ms = _markers(client, "microsoft")
    for _ in range(8):
        client.get("/auth/google/login?interactive=1", follow_redirects=False)
    assert _markers(client, "microsoft") == ms  # google retries never evict Microsoft's


# --- what must keep working ---------------------------------------------------

def test_newest_attempt_completes(client, connect):
    for _ in range(8):
        newest, _r = _start(client)
    r = _finish(client, newest)
    assert r.status_code == 200, r.text[:300]
    assert connect == [("google_personal", MEMBER, MEMBER)]


def test_two_tabs_both_stay_valid(client, connect):
    first, _ = _start(client)
    second, _ = _start(client)
    assert {f"_state_google_{first}", f"_state_google_{second}"} <= set(_markers(client, "google"))
    assert _finish(client, second).status_code == 200
    # The first tab's state was not trimmed: Authlib still accepts it (it is
    # not the "no longer valid" refusal).
    r = _finish(client, first)
    assert "no longer valid" not in r.text


def test_two_tabs_for_different_targets_each_finish_as_their_own(client, connect):
    """Before the per-state record, the one ``google_connect`` slot held the
    newest tab's target, so finishing the older tab connected the WRONG target
    and left the newer tab to sign in instead of connecting."""
    a, _ = _start(client, "google_personal")
    b, _ = _start(client, "google_youtube")
    assert _finish(client, a).status_code == 200
    assert _finish(client, b).status_code == 200
    assert connect == [("google_personal", MEMBER, MEMBER), ("google_youtube", MEMBER, None)]


def test_two_tabs_same_target_both_connect_newest_first(client, connect):
    a, _ = _start(client)
    b, _ = _start(client)
    assert _finish(client, b).status_code == 200
    assert _finish(client, a).status_code == 200
    assert len(connect) == 2


def test_other_session_data_survives_retries(client, app, connect):
    _heavy_session(client, app)
    before = _session(client)
    for _ in range(10):
        _start(client)
    after = _session(client)
    for key in ("user", "accounts", "post_login_next"):
        if key in before:
            assert after[key] == before[key], key
    # Still signed in: an authenticated endpoint still answers.
    assert client.get("/auth/google/connect/google_personal", follow_redirects=False).status_code == 302


def test_forged_unknown_and_reused_state_are_refused(client, connect):
    state, _ = _start(client)
    assert _finish(client, "forged-state").status_code == 400
    assert _finish(client, "").status_code == 400
    assert _finish(client, state).status_code == 200
    assert len(connect) == 1
    again = _finish(client, state)  # reuse
    assert again.status_code == 400 and len(connect) == 1


def test_evicted_attempt_says_start_again_and_binds_nothing(client, connect):
    states = [_start(client)[0] for _ in range(KEEP + 3)]
    r = _finish(client, states[0])
    assert r.status_code == 400
    assert "start again" in r.text.lower() and "newer attempt" in r.text
    assert connect == []  # never connected, never as another account
    # The evicted state's server-side row is gone as well.
    import asyncio, time
    cache = client.app.state.oauth.cache
    assert asyncio.run(cache.get(f"_state_google_{states[0]}")) is None
    # ...and the newest still completes.
    assert _finish(client, states[-1]).status_code == 200


# --- the helper ---------------------------------------------------------------

def test_evict_old_pending_keeps_newest_and_leaves_everything_else():
    s = {"user": {"email": "a@b.c"}, "accounts": [1, 2],
         "_state_google_old": {"exp": 1.0, "client": "google"},
         "_state_google_mid": {"exp": 2.0, "client": "google"},
         "_state_google_new": {"exp": 3.0, "client": "google"},
         "_state_microsoft_x": {"exp": 0.5, "client": "microsoft"},
         "_state_google_odd": "not-a-marker", "google_connect": {"slug": "s"}}
    gone = oauth_state.evict_old_pending(s, "google", keep=2)
    assert sorted(gone) == ["_state_google_mid", "_state_google_old"]
    assert set(s) == {"user", "accounts", "_state_google_new", "_state_microsoft_x",
                      "_state_google_odd", "google_connect"}
    assert oauth_state.evict_old_pending({}, "google") == []


# --- a leftover connect must not turn another attempt into a connect ----------

def test_abandoned_connect_then_plain_signin_is_not_a_connect(client, app, connect):
    _start(client, "google_personal")          # begun, never finished
    r = client.get("/auth/google/login?interactive=1", follow_redirects=False)
    assert r.status_code == 302
    r = _finish(client, _state_of(r))
    assert connect == [], "a plain sign-in was treated as a connect"
    assert r.status_code == 302 and "start again" not in r.text


def test_abandoned_connect_still_completes_as_itself(client, app, connect):
    a, _ = _start(client, "google_personal")
    r = client.get("/auth/google/login?interactive=1", follow_redirects=False)
    assert _finish(client, _state_of(r)).status_code == 302
    assert connect == []
    assert _finish(client, a).status_code == 200
    assert connect == [("google_personal", MEMBER, MEMBER)]


def test_plain_signin_then_connect_connects(client, app, connect):
    r = client.get("/auth/google/login?interactive=1", follow_redirects=False)
    plain = _state_of(r)
    c, _ = _start(client, "google_personal")
    assert _finish(client, c).status_code == 200
    assert connect == [("google_personal", MEMBER, MEMBER)]
    _finish(client, plain)
    assert connect == [("google_personal", MEMBER, MEMBER)]  # still only the connect


def test_two_connects_older_does_not_take_newer_target_and_slot_survives(client, connect):
    a, _ = _start(client, "google_personal")
    b, _ = _start(client, "google_youtube")
    assert _finish(client, a).status_code == 200
    assert connect == [("google_personal", MEMBER, MEMBER)]
    assert _finish(client, b).status_code == 200
    assert connect == [("google_personal", MEMBER, MEMBER), ("google_youtube", MEMBER, None)]


def test_unknown_state_after_connect_binds_nothing(client, connect):
    _start(client, "google_personal")
    r = _finish(client, "forged")
    assert r.status_code == 400 and "start again" in r.text
    assert connect == []
