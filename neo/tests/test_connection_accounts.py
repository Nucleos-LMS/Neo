"""The ACCOUNT dimension, and individualizing the org integrations.

Every org integration has a personal side: each person connects their own account.

What is pinned here:

  * ACCOUNT KEY — ``token_path(user, slug, account=...)`` is a third key on
    the credential path, so one person's work AND personal Google live on ONE
    row. This is the structural reason the per-person rows existed:
    ``token_path`` was keyed (person, slug) -> ONE token, so a second account
    REQUIRED a second shipped slug (google_altpersonal, for one).
  * NO BEHAVIOUR CHANGE AT account=None — every existing caller resolves the
    byte-identical path it did before. This is the invariant that makes the
    change safe to land before anything is migrated.
  * THE LABEL IS UNTRUSTED — it is usually an email the user typed and it
    becomes a directory name. Traversal is refused, never rewritten.
  * EXPLICIT ACCOUNT NEVER FALLS BACK — asking to act as one address and
    silently acting as the org (or another address) is the forgery the
    identity layer exists to prevent.
  * THE REQUESTER SEAM — a turn carries ECHO_REQUESTER the same way it
    carries ECHO_TASK_NUMBER, and a turn with no requester must not inherit
    the previous turn's principal.
  * WRAPPERS PREFER THEIR OWN — the org integrations resolve the requester's
    credential when they have one, and the shared one only under its owner's
    sharing setting.

All state is tmp-scoped (NEO_CREDS_DIR + NEO_STATE_DB);
no network, no real credentials.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest


ALEX = "alex@example.com"
EMERY = "sam@example.com"
GUEST = "guest@example.com"
PERSONAL = "alex.personal@example.net"


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)
    monkeypatch.delenv("NEO_PRIMARY_USER", raising=False)
    monkeypatch.setenv("NEO_PRIMARY_USER", ALEX)
    # connections reads the primary user once at import; another test may
    # have imported it already, so pin the module value too.
    from neo.core import connections as _c
    monkeypatch.setattr(_c, "PRIMARY_USER", ALEX, raising=False)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, role TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS connection_sharing "
                 "(slug TEXT PRIMARY KEY, policy TEXT)")
    conn.commit()
    conn.close()
    return creds, db


def _write(path: Path, blob) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(blob) if isinstance(blob, dict) else blob)
    return path


def _set(db: Path, sql: str, *params):
    conn = sqlite3.connect(str(db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


# --- the label is untrusted input that becomes a directory name -------------

@pytest.mark.parametrize("bad", [
    "../escape", "a/b", "a\\b", "", "   ", ".hidden", ".", "..", "x" * 200,
    "has space", "quote'", "semi;colon",
])
def test_account_label_refuses_anything_that_could_escape(env, bad):
    from neo.core import connections as c
    with pytest.raises(ValueError):
        c.safe_account(bad)


def test_account_label_normalizes_case_but_keeps_email_shape(env):
    from neo.core import connections as c
    assert c.safe_account("Alex.Personal@Example.NET") == PERSONAL


def test_account_dir_stays_inside_the_persons_namespace(env):
    creds, _ = env
    from neo.core import connections as c
    d = c.account_dir(ALEX, "google_personal", PERSONAL)
    assert str(d).startswith(str(c.user_creds_dir(ALEX)))


# --- account=None is byte-identical to the pre-account behaviour ------------

def test_default_slot_is_unchanged_for_primary(env):
    creds, _ = env
    from neo.core import connections as c
    assert c.token_path(ALEX, "clickup") == creds / "clickup_token.json"
    assert c.token_path(ALEX, "clickup", account=None) == creds / "clickup_token.json"


def test_default_slot_is_unchanged_for_a_teammate(env):
    creds, _ = env
    from neo.core import connections as c
    assert c.token_path(EMERY, "clickup") == creds / "users" / EMERY / "clickup_token.json"


def test_named_account_is_per_user_even_for_the_primary(env):
    """The flat creds dir is the single default slot. A second account must
    not land in it -- that is how one row ends up holding two identities."""
    creds, _ = env
    from neo.core import connections as c
    p = c.token_path(ALEX, "google_personal", account=PERSONAL)
    assert p.parent.parent.name == "accounts"
    assert p.parent.name == PERSONAL
    assert creds / "google_personal_token.json" != p


def test_flag_follows_its_token_into_the_account(env):
    from neo.core import connections as c
    tok = c.token_path(ALEX, "google_personal", account=PERSONAL)
    flag = c.flag_path(ALEX, "google_personal", account=PERSONAL)
    assert flag.parent == tok.parent


# --- enumeration + default pointer -----------------------------------------

def test_list_accounts_sees_default_slot_and_named_accounts(env):
    from neo.core import connections as c
    _write(c.token_path(EMERY, "google_personal"),
           {"access_token": "w", "account": "sam@example.com"})
    _write(c.token_path(EMERY, "google_personal", account="me@gmail.com"),
           {"access_token": "p", "account": "me@gmail.com"})
    got = {a["account"]: a for a in c.list_accounts(EMERY, "google_personal")}
    assert set(got) == {None, "me@gmail.com"}
    # the label comes from the token blob, not the directory name
    assert got[None]["label"] == "sam@example.com"
    assert got[None]["is_default"] is True


def test_default_pointer_moves_which_account_is_default(env):
    from neo.core import connections as c
    _write(c.token_path(ALEX, "google_personal"), {"access_token": "w"})
    _write(c.token_path(ALEX, "google_personal", account=PERSONAL),
           {"access_token": "p"})
    assert c.resolve_account(ALEX, "google_personal") is None
    c.set_default_account(ALEX, "google_personal", PERSONAL)
    assert c.resolve_account(ALEX, "google_personal") == PERSONAL
    c.set_default_account(ALEX, "google_personal", None)
    assert c.resolve_account(ALEX, "google_personal") is None


def test_pointer_at_a_deleted_account_is_ignored_not_followed(env):
    """Removing an account must not strand the provider on a dead path."""
    from neo.core import connections as c
    _write(c.token_path(ALEX, "google_personal"), {"access_token": "w"})
    c.set_default_account(ALEX, "google_personal", "gone@gmail.com")
    assert c.default_account(ALEX, "google_personal") is None


def test_a_corrupt_pointer_is_ignored(env):
    from neo.core import connections as c
    ptr = c._default_pointer(ALEX, "google_personal")
    _write(ptr, "../../etc")
    assert c.default_account(ALEX, "google_personal") is None


# --- credentials_for honours the account, and never falls through -----------

def test_explicit_account_resolves_that_account(env):
    from neo.core import connections as c
    want = _write(c.token_path(ALEX, "google_personal", account=PERSONAL),
                  {"access_token": "p"})
    g = c.credentials_for(ALEX, "google_personal", account=PERSONAL)
    assert (g.source, g.token_path) == ("own", want)


def test_explicit_missing_account_is_refused_not_downgraded(env):
    """The forgery guard: asked for one address, never silently act as another."""
    creds, _ = env
    from neo.core import connections as c
    _write(creds / "google_personal_token.json", {"access_token": "org"})
    _write(c.token_path(ALEX, "google_personal"), {"access_token": "default"})
    g = c.credentials_for(ALEX, "google_personal", account="nobody@example.com")
    assert g.source == "none" and g.token_path is None
    assert "nobody@example.com" in (g.deny_reason or "")


def test_account_traversal_is_refused_by_the_choke_point(env):
    from neo.core import connections as c
    g = c.credentials_for(ALEX, "google_personal", account="../../etc")
    assert g.source == "none" and g.deny_reason


# --- the requester seam -----------------------------------------------------

def test_current_principal_reads_and_normalizes_the_env(env, monkeypatch):
    from neo.core import connections as c
    assert c.current_principal() is None
    monkeypatch.setenv("ECHO_REQUESTER", "  Sam@Example.com ")
    assert c.current_principal() == EMERY


def test_turn_without_a_requester_does_not_inherit_the_previous_one(env):
    """A stale principal leaking into the next turn would act as the wrong
    person -- worse than having no principal at all."""
    from neo.core import runner
    assert runner._with_requester({"ECHO_REQUESTER": "old@x.com"}, None) == {}
    assert runner._with_requester({}, "A@B.com")["ECHO_REQUESTER"] == "a@b.com"


def test_requester_rides_into_the_spawned_sdk_options(env, tmp_path, monkeypatch):
    from neo.core import runner
    from neo.core.storage import Store
    # The router (4158 r3) refuses when the default store can't answer seat
    # lookups; the env fixture's hand-built two-table db can't. Give this
    # spawn a real migrated store that knows its requester.
    real_db = tmp_path / "router-state.db"
    st = Store(real_db)
    st.upsert_user(EMERY)
    monkeypatch.setenv("NEO_STATE_DB", str(real_db))
    opts = runner._build_sdk_options(
        session_uuid=None, resume=False, extra_flags=None,
        workspace=tmp_path, task_number=7, requester=EMERY,
    )
    assert opts.env["ECHO_REQUESTER"] == EMERY
    assert opts.env["ECHO_TASK_NUMBER"] == "7"


# --- resolve_token_file: own, else shared, but never for a denied person ----

def test_wrapper_resolver_prefers_the_requesters_own_credential(env):
    creds, _ = env
    from neo.core import connections as c
    shared = _write(creds / "clickup_token.json", {"api_key": "org"})
    mine = _write(c.token_path(EMERY, "clickup"), {"api_key": "mine"})
    assert c.resolve_token_file("clickup", user=EMERY, default=shared) == mine


def test_wrapper_resolver_falls_back_to_shared_when_the_owner_shares_it(env):
    """Somebody who connected nothing of their own uses the shared sign-in once
    its owner opened it to the whole team, and not before: "Ask me first" (also
    the setting nobody touched) hands nothing over unasked."""
    creds, db = env
    from neo.core import connections as c
    _set(db, "INSERT INTO users (email, role) VALUES (?, ?)", EMERY, "member")
    shared = _write(creds / "clickup_token.json", {"api_key": "org"})
    with pytest.raises(c.CredentialDenied):
        c.resolve_token_file("clickup", user=EMERY, default=shared)
    _set(db, "INSERT INTO connection_sharing (slug, policy) VALUES (?, ?)", "clickup", "org")
    assert c.resolve_token_file("clickup", user=EMERY, default=shared) == shared


def test_wrapper_resolver_refuses_a_guest_rather_than_sharing(env):
    creds, db = env
    from neo.core import connections as c
    _set(db, "INSERT INTO users (email, role) VALUES (?, ?)", GUEST, "guest")
    shared = _write(creds / "clickup_token.json", {"api_key": "org"})
    with pytest.raises(c.CredentialDenied):
        c.resolve_token_file("clickup", user=GUEST, default=shared)


def test_wrapper_resolver_uses_the_turn_principal_when_user_is_omitted(env, monkeypatch):
    creds, _ = env
    from neo.core import connections as c
    shared = _write(creds / "clickup_token.json", {"api_key": "org"})
    mine = _write(c.token_path(EMERY, "clickup"), {"api_key": "mine"})
    monkeypatch.setenv("ECHO_REQUESTER", EMERY)
    assert c.resolve_token_file("clickup", default=shared) == mine


# --- the wrappers actually honour it ----------------------------------------

def test_clickup_loads_the_requesters_own_key(env, monkeypatch):
    creds, _ = env
    from neo.core import connections as c
    from neo.domain import clickup
    _write(creds / "clickup_token.json", {"api_key": "org-key"})
    (creds / "clickup_enabled.flag").touch()
    mine = c.token_path(EMERY, "clickup")
    _write(mine, {"api_key": "emery-key"})
    (mine.parent / "clickup_enabled.flag").touch()

    monkeypatch.setattr(clickup, "TOKEN_FILE", creds / "clickup_token.json")
    monkeypatch.setattr(clickup, "FLAG_FILE", creds / "clickup_enabled.flag")
    assert clickup.ClickUpConfig.load(user=EMERY).api_key == "emery-key"
    assert clickup.ClickUpConfig.load(user=ALEX).api_key == "org-key"


def test_brex_loads_the_requesters_own_key(env, monkeypatch):
    creds, _ = env
    from neo.core import connections as c
    from neo.domain.app_plugins.brex import client as brex
    _write(creds / "brex_token.json", {"api_key": "org-key"})
    (creds / "brex_enabled.flag").touch()
    mine = c.token_path(EMERY, "brex")
    _write(mine, {"api_key": "emery-key"})
    (mine.parent / "brex_enabled.flag").touch()

    monkeypatch.setattr(brex, "TOKEN_FILE", creds / "brex_token.json")
    monkeypatch.setattr(brex, "FLAG_FILE", creds / "brex_enabled.flag")
    assert brex.BrexConfig.load(user=EMERY).api_key == "emery-key"
    assert brex.BrexConfig.load(user=ALEX).api_key == "org-key"


# --- registry: what is individualized, what stays shared, what is retiring --

INDIVIDUALIZED = [
    "clickup", "notion", "metabase", "brex", "salesforce", "easypost",
    "hubspot", "drata", "dropbox_sign",
]


@pytest.mark.parametrize("slug", INDIVIDUALIZED)
def test_org_integrations_are_individualized(env, slug):
    from neo.core import integrations_registry as reg
    assert reg.get_integration(slug).identity_mode == "split", (
        f"{slug} should prefer the requester's own credential"
    )


def test_salesforce_browser_is_personal(env):
    """A logged-in browser session IS one person's identity -- there is no
    org leg to fall back to."""
    from neo.core import integrations_registry as reg
    assert reg.get_integration("salesforce_browser").identity_mode == "personal"


@pytest.mark.parametrize("slug", [
    "github", "google_drive_sa", "google_admin", "google_youtube", "readai",
])
def test_genuinely_shared_assets_stay_org(env, slug):
    """One asset, not one person's login: an App installation, a service
    account, a Workspace-wide grant, a single channel, one subscription."""
    from neo.core import integrations_registry as reg
    assert reg.get_integration(slug).identity_mode == "org"


def test_per_person_rows_are_deprecated_with_a_migration_target(env):
    """These two name ONE human in code every deployment ships. They are not
    deleted in the same change that replaces them (a live token points at
    them), so the deprecation has to carry the route out."""
    from neo.core import integrations_registry as reg
    for slug, target in [
        ("google_altpersonal", "google_personal"),
        ("airbnb_devon_browser", "airbnb_browser"),
    ]:
        i = reg.get_integration(slug)
        if i is None:
            continue  # already retired from the registry: nothing left to route
        assert i.deprecated, f"{slug} should be marked deprecated"
        assert i.superseded_by[0] == target and i.superseded_by[1]


def test_a_deprecation_must_point_at_a_row_that_can_hold_accounts(env):
    """The import-time validator: a deprecation that names a single-account
    target is a dead end the migration tool cannot follow."""
    from neo.core import integrations_registry as reg
    assert reg.get_integration("google_personal").multi_account is True

    broken = reg.Integration(
        slug="x_old", display_name="x", kind="oauth", identity_mode="personal",
        deprecated="moved", superseded_by=("github", "someone"),
    )
    reg.REGISTRY.append(broken)
    try:
        with pytest.raises(ValueError, match="multi_account"):
            reg._validate_deprecations()
    finally:
        reg.REGISTRY.remove(broken)


def test_attribution_distinguishes_declared_mode_from_the_leg_used(env):
    """A split row that falls through to the org credential must be
    distinguishable in the audit from a genuinely org-only one -- otherwise
    "who used the shared key, and did they have their own?" is unanswerable.
    """
    creds, db = env
    from neo.core import connections as c
    import sqlite3
    _set(db, "INSERT OR REPLACE INTO users(email, role) VALUES (?, ?)",
         EMERY, "member")
    for slug in ("clickup", "readai"):
        _set(db, "INSERT OR REPLACE INTO connection_sharing(slug, policy) "
                 "VALUES (?, ?)", slug, "org")
    _write(creds / "clickup_token.json", {"api_key": "org"})
    _write(creds / "readai_token.json", {"access_token": "org"})

    c.credentials_for(EMERY, "clickup", action="a")     # split -> org leg
    c.credentials_for(EMERY, "readai", action="b")      # org row

    conn = sqlite3.connect(str(db))
    rows = dict(conn.execute(
        "SELECT app, mode || '/' || source FROM connection_use_log").fetchall())
    conn.close()
    assert rows["clickup"] == "split/org", "a split row fell through to org"
    assert rows["readai"] == "org/org", "readai is one shared subscription"
