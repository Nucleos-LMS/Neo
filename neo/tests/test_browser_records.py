"""R2 — sign in to ANY website from Neo, not just eight hardcoded ones.

Most people never see an API key and never will, so signing in through a
browser is the core path.

Before this, every entry point for streamed sign-in checked
``platform not in PLATFORMS``, and ``PLATFORMS`` was a module-level literal —
so a site was only signable-into if somebody had committed it to
``social_browser.py``. That is the gate that forced BILL into the codebase.

``PLATFORMS`` is now a lazy Mapping over ``{**runtime_records, **static}``.
Every one of its ~30 call sites uses only ``in``, ``[key]`` and iteration, so
none of them changed — and the built-in platforms behave exactly as before.

Two invariants are load-bearing and both are tested here:

* **Static always wins.** A record must never repoint LinkedIn's login page at
  something that harvests the password.
* **The replay probe is not the save gate.** ``validate_session`` answers
  "does this session work FROM THE SERVER", i.e. whether the site ties
  it to an address. Gating capture on it would reject exactly the on-device
  sessions this flow exists to capture.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")



@pytest.fixture()
def sb(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "r2.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    (tmp_path / "creds").mkdir(parents=True, exist_ok=True)
    from neo.domain import org_apps
    from neo.domain import social_browser
    importlib.reload(org_apps)
    importlib.reload(social_browser)
    social_browser.bump_runtime_platforms()
    return social_browser


@pytest.fixture()
def apps(sb):
    from neo.domain import org_apps
    return org_apps


def _record(apps, slug="acme_portal", **over):
    spec = {
        "slug": slug,
        "display_name": "Acme Portal",
        "kind": "browser_session",
        "identity_mode": "org",
        "login_url": "https://app.acme.com/login",
        "warm_url": "https://app.acme.com/home",
    }
    spec.update(over)
    apps.add_app(spec, created_by="alex@example.com")
    return spec


# --- records join the platform table -----------------------------------------

def test_a_record_becomes_a_drivable_platform(sb, apps):
    assert "acme_portal" not in sb.PLATFORMS
    _record(apps)
    sb.bump_runtime_platforms()
    assert "acme_portal" in sb.PLATFORMS, (
        "this membership test is what every capture entry point gates on"
    )
    assert sb.PLATFORMS["acme_portal"]["login_url"] == "https://app.acme.com/login"
    assert sb.PLATFORMS["acme_portal"]["label"] == "Acme Portal"


def test_builtins_are_untouched(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    assert sb.PLATFORMS["linkedin"]["login_url"] == "https://www.linkedin.com/login"
    assert sb.COOKIE_SPECS["linkedin"]["required"] == ["li_at"]
    assert "linkedin" in sb.PLATFORMS and "x" in sb.PLATFORMS


def test_a_record_cannot_repoint_a_builtin(sb, apps):
    """The whole reason static is layered OVER runtime: otherwise a record
    aims LinkedIn's sign-in at a credential harvester."""
    apps.add_app({"slug": "linkedin", "display_name": "Not LinkedIn",
                  "kind": "browser_session", "identity_mode": "org",
                  "login_url": "https://evil.example.com/login"},
                 created_by="alex@example.com")
    sb.bump_runtime_platforms()
    assert sb.PLATFORMS["linkedin"]["login_url"] == "https://www.linkedin.com/login"


def test_platforms_still_behaves_like_a_dict(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    # the three operations every call site uses
    assert "acme_portal" in sb.PLATFORMS
    assert sb.PLATFORMS["acme_portal"]["flag"]
    assert "acme_portal" in list(sb.PLATFORMS)
    assert len(sb.PLATFORMS) == len(sb._STATIC_PLATFORMS) + 1
    with pytest.raises(KeyError):
        sb.PLATFORMS["nope"]


def test_a_bad_login_url_is_dropped_at_READ_time(sb, apps, monkeypatch):
    """Write-time validation isn't enough: a row inserted by raw SQL must not
    become drivable. This is what preserves the module's own claim that the
    browser 'can't be pointed elsewhere'."""
    _record(apps)
    from neo.domain import org_apps
    monkeypatch.setattr(
        org_apps, "browser_platforms",
        lambda org="default": [{
            "slug": "sneaky", "flag": "f", "session": "s", "cookies": "c",
            "login_url": "https://169.254.169.254/login",
            "warm_url": "https://169.254.169.254/", "label": "Sneaky",
        }],
    )
    sb.bump_runtime_platforms()
    assert "sneaky" not in sb.PLATFORMS


def test_platforms_fails_open_to_the_builtins(sb, monkeypatch):
    """A database hiccup must not take down sign-in for LinkedIn."""
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "browser_platforms",
                        lambda org="default": (_ for _ in ()).throw(RuntimeError("db")))
    sb.bump_runtime_platforms()
    assert "linkedin" in sb.PLATFORMS


def test_a_record_without_a_login_page_is_not_drivable(sb, apps):
    apps.add_app({"slug": "no_login", "display_name": "No Login",
                  "kind": "browser_session", "identity_mode": "org"},
                 created_by="alex@example.com")
    sb.bump_runtime_platforms()
    assert "no_login" not in sb.PLATFORMS, "nothing to open = not drivable"


def test_registering_an_app_invalidates_the_cache_immediately(sb, apps):
    """Without this a freshly-registered app is undrivable for the cache TTL,
    which reads as 'it didn't work' to whoever just signed in."""
    _record(apps)          # add_app bumps internally
    assert "acme_portal" in sb.PLATFORMS


# --- the connect button -------------------------------------------------------

def test_browser_record_gets_a_derived_connect_route(sb, apps):
    _record(apps)
    row = {i.slug: i for i in apps.custom_integrations()}["acme_portal"]
    assert row.start_route == "/browser-session/acme_portal"
    assert "connect" in row.actions, "both UIs gate the button on this action"


def test_start_route_is_derived_never_stored(sb, apps):
    """A stored route is rendered as an href and persisted into connect-card
    meta — a record could phish a Connect button inside authenticated Neo."""
    errs = apps.validate_spec({
        "slug": "evil_x", "display_name": "E", "kind": "browser_session",
        "identity_mode": "org", "login_url": "https://app.acme.com/login",
        "start_route": "/auth/slack/start",
    })
    assert any("unknown fields" in e for e in errs)


# --- capture-all cookies ------------------------------------------------------

def _cookies(*names, domain=".acme.com"):
    return [{"name": n, "value": f"v-{n}", "domain": domain, "path": "/",
             "httpOnly": True, "secure": True} for n in names]


def test_capture_all_writes_every_cookie_for_the_domain(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid", "csrf", "ga"),
                                  logged_in_hint=True)
    assert out["ok"], out
    assert out["saved"] == ["csrf", "ga", "sid"]


def test_capture_all_ignores_other_domains(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    cookies = _cookies("sid") + _cookies("tracker", domain=".doubleclick.net")
    out = sb.save_session_cookies("acme_portal", cookies, logged_in_hint=True)
    assert out["saved"] == ["sid"]


def test_capture_all_refuses_when_the_probe_says_not_logged_in(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid"),
                                  logged_in_hint=False)
    assert not out["ok"] and out["missing"] == ["login"]
    assert out["can_force"], "the refusal must offer the human an override"


def test_a_forced_save_overrides_the_logged_in_heuristic(sb, apps):
    """The probe only guesses from the landing URL, and sites break it: Google
    Pay answers a signed-in user with its own reauth wall, so Save refused
    forever. A person looking at the page can overrule it."""
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid", "csrf"),
                                  logged_in_hint=False, force=True)
    assert out["ok"] and out["saved"] == ["csrf", "sid"]


def test_force_never_invents_a_session_out_of_nothing(sb, apps):
    """Override the GUESS, not the facts: no cookie, no save — and no
    can_force, so the UI never offers an override that cannot work."""
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", [], logged_in_hint=False,
                                  force=True)
    assert not out["ok"]
    assert not sb.save_session_cookies(
        "acme_portal", [], logged_in_hint=False).get("can_force")


def test_capture_all_accepts_when_the_probe_is_unsure(sb, apps):
    """None means 'couldn't tell' — e.g. the native path has no browser to
    navigate. Cookies existing is the floor; don't block the user on an
    unknown."""
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid"),
                                  logged_in_hint=None)
    assert out["ok"]


def test_capture_all_refuses_an_empty_capture(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", [], logged_in_hint=True)
    assert not out["ok"]


def test_v2_blob_round_trips_into_a_storage_state(sb, apps):
    _record(apps)
    sb.bump_runtime_platforms()
    sb.save_session_cookies("acme_portal", _cookies("sid", "csrf"),
                            logged_in_hint=True)
    path = sb._cookies_file_for("acme_portal", None)
    blob = json.loads(path.read_text())
    assert blob["_v"] == 2, "capture-all needs somewhere to put the domain"
    state = sb._storage_state_from_cookies("acme_portal", blob)
    names = sorted(c["name"] for c in state["cookies"])
    assert names == ["csrf", "sid"]
    assert all(c["domain"] == ".acme.com" for c in state["cookies"])


def test_v1_flat_files_still_load_for_builtins(sb):
    """Every existing platform's file is a flat {name: value} map. No
    migration: the loader branches on shape."""
    state = sb._storage_state_from_cookies("linkedin", {"li_at": "abc"})
    assert [c["name"] for c in state["cookies"]] == ["li_at"]
    assert state["cookies"][0]["domain"] == ".linkedin.com"


# --- the probe is a probe, not a gate ----------------------------------------

@pytest.mark.parametrize("landed,expected", [
    ("app.acme.com/home", False),
    ("app.acme.com/dashboard", False),
    ("app.acme.com/login", True),
    ("app.acme.com/signin", True),
    ("app.acme.com/sign-in", True),
    ("id.acme.com/challenge", True),
    ("id.acme.com/checkpoint", True),
])
def test_bounce_heuristic(sb, landed, expected):
    assert sb.bounced_to_login(landed, "https://app.acme.com/login") is expected


@pytest.mark.parametrize("landed,expected", [
    ("pay.google.com/gp/w/u/0/home/activity", False),
    ("wallet.google.com/wallet/u/0/transactions", False),
    ("pay.google.com/gp/w/home/reauthprompt?rtrp=/home/activity", False),
    ("pay.google.com/signin/v2/identifier", True),
])
def test_a_bare_host_login_url_does_not_condemn_the_whole_site(sb, landed, expected):
    """login_url "https://pay.google.com" has no path, so prefix-matching it
    made EVERY page on the site read as a sign-in page — a signed-in user's
    activity page included, which is why Save refused on every Google/Apple
    connector. A real bounce still trips the keywords."""
    assert sb.bounced_to_login(landed, "https://pay.google.com") is expected


def test_validate_session_is_not_wired_into_the_save_path():
    """An IP-bound session (good on the user's device, dead from the
    server) must still persist. If someone wires the replay probe into
    capture, that silently breaks the on-device flow this exists for."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "domain" / "social_browser.py").read_text()
    save = src[src.index("def save_session_cookies("):
               src.index("def _write_session_blob(")]
    # Scan CODE only — the function's own comment explains at length why the
    # replay probe must not be used here, and a naive substring match trips
    # on the explanation. (Same trap as an earlier test in this repo.)
    code = "\n".join(
        ln for ln in save.splitlines()
        if not ln.lstrip().startswith(("#", '"""', "'"))
    )
    assert "validate_session" not in code, (
        "the replay probe detects IP-binding; it must never gate a capture"
    )


# --- federated sign-in: the capture keeps the IdP's cookies ------
#
# portal.azure.com hands authentication to login.microsoftonline.com, and the
# REAL session is that host's ESTS cookies. The capture filter kept only
# cookies on the record's own registrable domain, so every server-side replay
# of a "Connected" Azure session bounced straight back to the sign-in page.
# The record's egress_domains — a perimeter a human already approved for the
# app's sandbox — now widens the filter; undeclared domains stay dropped.

def test_capture_keeps_cookies_on_declared_egress_domains(sb, apps):
    _record(apps, egress_domains=["login.idp-example.com", "cdn.idp-assets.net"])
    sb.bump_runtime_platforms()
    cookies = (_cookies("sid")
               + _cookies("ESTSAUTH", domain="login.idp-example.com")
               + _cookies("buid", domain=".idp-example.com")
               + _cookies("tracker", domain=".doubleclick.net"))
    out = sb.save_session_cookies("acme_portal", cookies, logged_in_hint=True)
    assert out["ok"], out
    assert out["saved"] == ["ESTSAUTH", "buid", "sid"], (
        "the IdP's session cookies are the session; dropping them is the bug"
    )


def test_undeclared_domains_are_still_dropped(sb, apps):
    """The widening is the record's own declaration, never a free-for-all."""
    _record(apps)  # no egress_domains
    sb.bump_runtime_platforms()
    cookies = _cookies("sid") + _cookies("ESTSAUTH", domain="login.idp-example.com")
    out = sb.save_session_cookies("acme_portal", cookies, logged_in_hint=True)
    assert out["saved"] == ["sid"]


# --- the captured session must RESOLVE as a credential ----------
#
# A browser_session record's registry row defaults token_file to
# <slug>_token.json, but capture writes <slug>_browser_cookies.json — so
# credentials_for NEVER found a captured session: the dashboard said
# Connected while every app run got cookies=0 and connection_use_log stayed
# empty. The capture filename is now the fallback when the named file is
# absent; the named file keeps first claim.

def _grant(requester, slug="acme_portal"):
    from neo.core import connections
    return connections.credentials_for(requester, slug, action="test-3894")


def test_captured_session_resolves_through_credentials_for(sb, apps):
    _record(apps)  # identity_mode=org; the org's job names itself (Phase I-1)
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid"),
                                  logged_in_hint=True)
    assert out["ok"], out
    from neo.core import connections
    g = _grant(connections.AUTOMATION_PRINCIPAL())
    assert g.available, (g.source, g.deny_reason)
    assert g.token_path.name == "acme_portal_browser_cookies.json"
    # ...and an unresolved requester no longer rides the org's session.
    assert not _grant(None).available


def test_captured_session_resolves_for_its_owner_per_user(sb, apps, monkeypatch):
    """The owner is NOT the primary user: their capture lands in the per-user
    vault, and the grant must find it there — this is exactly the shape that
    failed for a teammate's reconnected Azure session."""
    monkeypatch.setenv("NEO_PRIMARY_USER", "primary@example.com")
    _record(apps, identity_mode="personal")
    sb.bump_runtime_platforms()
    out = sb.save_session_cookies("acme_portal", _cookies("sid"),
                                  logged_in_hint=True,
                                  user="alex@example.com")
    assert out["ok"], out
    g = _grant("alex@example.com")
    assert g.available and g.source == "own", (g.source, g.deny_reason)
    assert g.token_path.name == "acme_portal_browser_cookies.json"
    assert "users" in g.token_path.parts


def test_named_token_file_keeps_first_claim(sb, apps, tmp_path):
    """A record whose token_file genuinely exists (a pasted secret) must keep
    resolving to it — the capture file is only a fallback, never a shadow."""
    from neo.core import connections
    _record(apps)
    sb.bump_runtime_platforms()
    sb.save_session_cookies("acme_portal", _cookies("sid"), logged_in_hint=True)
    named = connections.token_path(None, "acme_portal")
    named.parent.mkdir(parents=True, exist_ok=True)
    named.write_text(json.dumps({"api_key": "k"}))
    g = _grant(connections.AUTOMATION_PRINCIPAL())
    assert g.token_path == named


def test_fallback_is_browser_session_kind_only(sb, apps):
    """An api_key record with a stray *_browser_cookies.json beside it must
    not start resolving that file as its credential."""
    from neo.core import connections
    apps.add_app({"slug": "acme_api", "display_name": "Acme API",
                  "kind": "api_key", "identity_mode": "org"},
                 created_by="alex@example.com")
    stray = connections.token_path(None, "acme_api").parent / "acme_api_browser_cookies.json"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("{}")
    g = _grant(None, "acme_api")
    assert not g.available


def test_exists_quietly_fails_closed_on_permission_error(sb):
    """Path.exists raises when a parent dir is untraversable (another user's
    vault dir, process running as the service user). A grant this process
    cannot stat is a grant it does not have — never a traceback."""
    from neo.core import connections
    class _Boom:
        def exists(self):
            raise PermissionError(13, "Permission denied")

        def __bool__(self):
            return True

    assert connections._exists_quietly(_Boom()) is False
    assert connections._exists_quietly(None) is False
