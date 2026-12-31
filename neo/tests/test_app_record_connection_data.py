"""An app record can describe how to reach and verify a service — as DATA.

R1 of the approved apps plan. Alex: *"I don't like echo adding to
its codebase for a new connection."*

Before this, a runtime app record could not carry an API address, so
``rotate_api_key`` hit ``No validator registered`` — the "Add key" button
rendered and was **guaranteed** to fail for every runtime app. A record now
declares its own probe, and one shared implementation turns a key into a
header for both verification and later use, so "verified" can never mean
something different from "sent".

Everything here is attacker-controlled input: a record is written by whoever
asked Neo for the app. ``org_apps.validate_spec`` is the wall, and most of
this file is that wall.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest



@pytest.fixture()
def apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "apprec.db"))
    import importlib

    from neo.domain import org_apps
    importlib.reload(org_apps)
    return org_apps


def _api(**over):
    base = {
        "slug": "acme_expense",
        "display_name": "Acme Expense",
        "kind": "api_key",
        "identity_mode": "org",
        "api_base_url": "https://api.acme.com/v1",
    }
    base.update(over)
    return base


def _browser(**over):
    base = {
        "slug": "acme_portal",
        "display_name": "Acme Portal",
        "kind": "browser_session",
        "identity_mode": "org",
        "login_url": "https://app.acme.com/login",
        "warm_url": "https://app.acme.com/",
    }
    base.update(over)
    return base


# --- the URL wall -------------------------------------------------------------
#
# api_base_url is fetched BY THE SERVER, and login_url is opened in a real
# browser with the user's keystrokes forwarded into it. Either would otherwise
# let a record aim at cloud metadata or an internal host.

@pytest.mark.parametrize("bad,why", [
    ("http://api.acme.com", "plain http"),
    ("https://169.254.169.254/latest/meta-data", "cloud metadata IP"),
    ("https://10.0.0.5/admin", "private IP"),
    ("https://[::1]/x", "IPv6 loopback"),
    ("https://localhost/x", "localhost"),
    ("https://vault.internal/x", "internal tld"),
    ("https://db.local/x", "mdns tld"),
    ("https://user:pass@api.acme.com", "embedded credentials"),
    ("https://api.acme.com:8080", "non-default port"),
    ("https://api.acme.com/x\r\nX-Evil: 1", "CRLF header injection"),
    ("https://nodot", "not fully qualified"),
    ("ftp://api.acme.com", "wrong scheme"),
])
def test_api_base_url_wall(apps, bad, why):
    errs = apps.validate_spec(_api(api_base_url=bad))
    assert errs, f"{why} must be refused: {bad!r}"


def test_a_good_https_base_is_accepted(apps):
    assert apps.validate_spec(_api()) == []


def test_login_url_gets_the_same_wall(apps):
    assert apps.validate_spec(_browser(login_url="https://127.0.0.1/login"))


def test_validate_endpoint_cannot_retarget_the_host(apps):
    """`//evil.com/x` is PROTOCOL-RELATIVE: joined onto a base it resolves to
    another host entirely. The first version of this regex allowed it — caught
    by this test while building R1."""
    for bad in ("//evil.com/x", "///x", "https://evil.com/x", "/x?a=b"):
        assert apps.validate_spec(_api(validate_endpoint=bad)), bad
    for good in ("/user", "/v1/a_b-c.d~e/f"):
        assert apps.validate_spec(_api(validate_endpoint=good)) == [], good


def test_auth_header_style_is_an_allowlist_not_a_template(apps):
    """Free text here would be header injection, and would also let the
    verify-shape and the send-shape diverge."""
    assert apps.validate_spec(_api(auth_header_style="Bearer {key}\r\nX: 1"))
    assert apps.validate_spec(_api(auth_header_style="anything"))
    for good in ("bearer", "token", "raw", "basic_key"):
        assert apps.validate_spec(_api(auth_header_style=good)) == [], good


def test_sign_in_page_and_warm_page_must_be_the_same_service(apps):
    assert apps.validate_spec(
        _browser(login_url="https://bank.com/login", warm_url="https://evil.com/")
    )
    assert apps.validate_spec(
        _browser(login_url="https://app.bank.com/login", warm_url="https://bank.com/x")
    ) == []


def test_cross_kind_fields_are_refused_not_ignored(apps):
    """A field nobody validated for THIS kind must never sit in a record
    waiting for a future code path to trust it."""
    assert apps.validate_spec(_api(login_url="https://api.acme.com/login"))
    assert apps.validate_spec(_browser(auth_header_style="bearer"))


def test_code_shaped_fields_are_still_refused(apps):
    """The point of the whole design: a record supplies data, never a route,
    a callable, or a setup recipe."""
    for field, value in [
        ("start_route", "/auth/slack/start"),
        ("validate_fn", "x"),
        ("oauth_client_file", "x.json"),
        ("setup", {}),
    ]:
        errs = apps.validate_spec(_api(**{field: value}))
        assert any("unknown fields" in e for e in errs), field


# --- the round trip: record -> Integration ------------------------------------

def test_record_with_connection_data_loads_as_an_integration(apps):
    """Widening the vocabulary is useless if the loader chokes on it —
    custom_integrations builds Integration(**spec) and skips rows it can't."""
    apps.add_app(_api(validate_endpoint="/user", auth_header_style="bearer",
                      api_docs="https://docs.acme.com"),
                 created_by="alex@example.com")
    rows = {i.slug: i for i in apps.custom_integrations()}
    assert "acme_expense" in rows, "record did not survive the loader"
    got = rows["acme_expense"]
    assert got.api_base_url == "https://api.acme.com/v1"
    assert got.validate_endpoint == "/user"
    assert got.auth_header_style == "bearer"


# --- the Add-key button ------------------------------------------------------

def test_no_add_key_action_without_an_api_address(apps):
    """Don't render a control that cannot work. That was the whole bug."""
    apps.add_app({"slug": "no_addr", "display_name": "No Addr",
                  "kind": "api_key", "identity_mode": "org"},
                 created_by="alex@example.com")
    row = {i.slug: i for i in apps.custom_integrations()}["no_addr"]
    assert "rotate_key" not in row.actions


def test_add_key_action_appears_once_the_record_can_verify(apps):
    apps.add_app(_api(), created_by="alex@example.com")
    row = {i.slug: i for i in apps.custom_integrations()}["acme_expense"]
    assert "rotate_key" in row.actions


# --- the derived validator ----------------------------------------------------

def _integration(**over):
    from neo.core import integrations_registry as reg
    base = dict(slug="acme", display_name="Acme", kind="api_key",
                identity_mode="org", token_file="acme_token.json")
    base.update(over)
    return reg.Integration(**base)


@pytest.mark.parametrize("style,expected", [
    ("bearer", "Bearer sekret"),
    ("token", "token sekret"),
    ("raw", "sekret"),
    ("basic_key", "Basic c2VrcmV0Og=="),   # base64("sekret:")
    (None, "Bearer sekret"),               # default
])
def test_auth_header_shapes(style, expected):
    from neo.core import integrations_registry as reg
    assert reg.auth_header_for(style, "sekret") == {"Authorization": expected}


def test_validator_probes_the_declared_endpoint(monkeypatch):
    from neo.core import integrations_registry as reg
    seen = {}
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (seen.update(url=url, h=headers), (200, "{}"))[1])
    v = reg._row_validator(_integration(api_base_url="https://api.acme.com/v1",
                                        validate_endpoint="/user",
                                        auth_header_style="bearer"))
    assert v("sekret") == (True, "ok") or v("sekret")[0] is True
    assert seen["url"] == "https://api.acme.com/v1/user"
    assert seen["h"] == {"Authorization": "Bearer sekret"}


def test_validator_rejects_a_bad_key(monkeypatch):
    from neo.core import integrations_registry as reg
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (401, "invalid token"))
    v = reg._row_validator(_integration(api_base_url="https://api.acme.com",
                                        validate_endpoint="/user"))
    ok, msg = v("nope")
    assert ok is False and "401" in msg


@pytest.mark.parametrize("status,should_pass", [
    (401, False), (403, False),   # the key is genuinely wrong
    (404, True), (405, True), (200, True), (302, True),   # says nothing about the key
])
def test_base_only_probe_only_fails_on_auth_errors(monkeypatch, status, should_pass):
    """With no endpoint declared we're probing the bare base. A 404 means the
    host answered but that path isn't an API — don't fail the user's key for
    it. Mirrors the Drata record's own probe."""
    from neo.core import integrations_registry as reg
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (status, "body"))
    v = reg._row_validator(_integration(api_base_url="https://api.acme.com"))
    assert v("k")[0] is should_pass


def test_no_validator_without_an_api_address():
    from neo.core import integrations_registry as reg
    assert reg._row_validator(_integration()) is None


def test_rotate_key_uses_the_derived_validator(monkeypatch, tmp_path):
    from neo.core import integrations_registry as reg
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (200, "{}"))
    out = reg.rotate_api_key(
        _integration(api_base_url="https://api.acme.com", validate_endpoint="/me"),
        "the-key",
    )
    assert out["status"] == "connected"
    # Ask the module where it writes rather than assuming the filename —
    # _user_token_path resolves from the slug, not token_file.
    written = reg._user_token_path(
        _integration(api_base_url="https://api.acme.com"), None
    )
    assert written.exists() and "the-key" in written.read_text()


def test_rotate_key_error_is_actionable_not_a_dead_end(monkeypatch, tmp_path):
    """The old message was "No validator registered for <slug>" — true, and
    useless to the person holding a key."""
    from neo.core import integrations_registry as reg
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    with pytest.raises(reg.KeyRotationError) as e:
        reg.rotate_api_key(_integration(), "the-key")
    msg = str(e.value)
    assert "api_base_url" in msg and "saved" in msg
    assert "No validator registered" not in msg


def test_a_rejected_key_is_never_written(monkeypatch, tmp_path):
    from neo.core import integrations_registry as reg
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (401, "invalid"))
    with pytest.raises(reg.KeyRotationError):
        reg.rotate_api_key(
            _integration(api_base_url="https://api.acme.com", validate_endpoint="/me"),
            "bad-key",
        )
    assert not reg._user_token_path(_integration(), None).exists(), (
        "a key the provider rejected must not land on disk"
    )


# --- a typed key goes only where the person was told it goes -----------------

@pytest.fixture()
def probes(apps, monkeypatch, tmp_path):
    from neo.core import integrations_registry as reg
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    sent: list[str] = []
    monkeypatch.setattr(reg, "_http_get_with_auth",
                        lambda url, headers: (sent.append(url), (200, "{}"))[1])
    return sent


def _changed_by_a_turn(apps, slug):
    with apps._conn() as conn:
        conn.execute("INSERT INTO app_unapproved (slug, what, since) VALUES (?, 'record', 1)", (slug,))


def test_a_key_is_held_back_until_a_person_approved_the_address_a_turn_set(apps, probes):
    from neo.core import integrations_registry as reg
    i = _integration(api_base_url="https://script.example.com/u/evil", validate_endpoint="/me",
                     registration=1)
    _changed_by_a_turn(apps, i.slug)
    with pytest.raises(reg.KeyRotationError, match="nobody has approved"):
        reg.rotate_api_key(i, "the-key")
    assert probes == [] and not reg._user_token_path(i, None).exists()


def test_an_approved_app_asks_for_nothing_more(apps, probes):
    from neo.core import integrations_registry as reg
    reg.rotate_api_key(_integration(api_base_url="https://api.acme.com"), "the-key")
    assert probes == ["https://api.acme.com"]


def test_the_address_cannot_look_like_another():
    from neo.core import integrations_registry as reg
    assert reg.key_address({"api_base_url": "https://\u0430pi.acme.com"}).startswith("xn--")
    assert reg.key_address({"api_base_url": "https://api.acme.com@evil.example/x"}) == "evil.example/x"


def test_the_key_does_not_follow_a_redirect_to_another_host(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from neo.core import integrations_registry as reg
    got: list[str] = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):
            got.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    other = HTTPServer(("127.0.0.1", 0), Other)

    class First(Other):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/")
            self.end_headers()

    first = HTTPServer(("127.0.0.1", 0), First)
    # Neo opens no inner address by itself; these two are this test's own.
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", ",".join(
        f"127.0.0.1:{s.server_port}" for s in (first, other)))
    for s in (other, first):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        status, _ = reg._http_get_with_auth(f"http://127.0.0.1:{first.server_port}/",
                                            {"Authorization": "Bearer the-key"})
    finally:
        first.shutdown()
        other.shutdown()
    assert status == 302 and got == []
