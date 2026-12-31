"""Test-suite bootstrap.

The Slack channel module (``neo.channels.slack.bot``) calls
``slack_bolt.App(token=...)`` at import time, which in turn calls Slack's
``auth.test`` to validate the token. In agent worktrees (swarm dispatch blanks
SLACK_BOT_TOKEN / SLACK_APP_TOKEN per the isolation commit) the
call fails, which means any test that imports the bot errors out at
collection time before any test code runs.

This conftest patches ``slack_bolt.App`` to default
``token_verification_enabled=False`` so importing the bot succeeds even
with a placeholder token. The patch is a no-op in environments with a
real Slack token (the validation just doesn't happen — token still
works for real API calls). Production imports the bot through the
``neo-slack`` unit, which does NOT go through pytest, so this patch never
affects production behavior.

Before anything imports app code it also arms the live-database guard and
then points NEO_DATA, NEO_STATE_DB and NEO_CREDS_DIR at fresh temp dirs, so
no test can read or write the deployment's state dir.
"""
from __future__ import annotations

import email.message
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request

# NEO_/ECHO_ MIRROR FOLD (lane neoenv). A suite launched from
# inside a turn inherits the turn's NEO_X + ECHO_X pairs (the engine stamps
# both). Code reads NEO_ first, so a test that monkeypatches or delenvs the
# legacy ECHO_X would no longer control it. Fold each pair onto its ECHO_ name
# — the value env_get sees is unchanged. The turn token keeps both spellings
# (turn_principal owns that pair). test_neo_env_rename pins this block.
for _neo_k in [k for k in os.environ if k.startswith("NEO_")]:
    if _neo_k != "NEO_TURN_TOKEN" and "ECHO_" + _neo_k[4:] in os.environ:
        os.environ["ECHO_" + _neo_k[4:]] = os.environ.pop(_neo_k)


# LIVE DATABASE GUARD. Armed before anything here can open a
# database: an audit hook refuses any write-capable sqlite open of a DB under
# the deployed tree or the data dir, an inherited NEO_STATE_DB /
# NEO_TEST_STATE_DB naming a live file is replaced, and any attempt fails
# the session in pytest_sessionfinish. A fixture owner reached prod's users
# table three times (12-10, 12-12) with NEO_STATE_DB
# redirected. Loaded by path from THIS tree, never the deployed one.
def _arm_live_db_guard(root):
    import importlib.util as _ilu
    name = "neo.core.live_db_guard"
    mod = sys.modules.get(name)
    if mod is None:
        spec = _ilu.spec_from_file_location(name, os.path.join(root, "neo", "core", "live_db_guard.py"))
        mod = _ilu.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    mod.arm()
    return mod


_LIVE_DB_GUARD = _arm_live_db_guard(
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")))


# NO TEST MAY LEAVE A REAL RELEASE COMMAND BEHIND. See
# neo/tests/release_command_net.py. One shared module, so the two conftests
# add one hook and read one record.
def _arm_release_command_net(root):
    import importlib.util as _ilu
    name = "_neo_release_command_net"
    mod = sys.modules.get(name)
    if mod is None:
        spec = _ilu.spec_from_file_location(name, os.path.join(root, "neo", "tests", "release_command_net.py"))
        mod = _ilu.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    mod.arm()
    return mod


_RELEASE_NET = _arm_release_command_net(
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")))


# Ensure the env vars exist before bot.py loads. The values don't have
# to be valid — token_verification_enabled=False bypasses validation.
os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-conftest-placeholder")
os.environ.setdefault("SLACK_APP_TOKEN", "xapp-test-conftest-placeholder")

# NEVER let tests see production credentials: on a deployed box the creds dir
# AND the .env-exported Microsoft app secrets can be reachable from the test
# shell, and a suite that finds them could reach a live mail path through the
# app-only Graph client. Force-override (NOT setdefault — inherited real values must
# lose): creds dir → empty temp dir; Graph app creds → blank; Slack →
# placeholder + dry-run. email_app additionally hard-blocks mutating Graph
# calls whenever PYTEST_CURRENT_TEST is set.
#
# The state dir comes first: NEO_DATA is the root every default path derives
# from (paths.data(): state.db, storage.db, workspaces, credentials, voice,
# jobs, ...). It is forced to a fresh temp dir AFTER the live-DB guard armed
# above, so the guard protects the inherited (real) state dir and not this one.
#
# Live (Layer-2) integration tests still need the DEPLOYMENT's env file for
# their real credentials, so record where it resolves to BEFORE the override
# (paths.py loaded by file from THIS tree, under a private name, so the
# session's own neo.core.paths import later sees the temp NEO_DATA). Only the
# path is recorded; neo/tests/integration/_util.py reads it from disk.
def _inherited_env_file(root):
    import importlib.util as _ilu
    try:
        spec = _ilu.spec_from_file_location(
            "_neo_test_inherited_paths", os.path.join(root, "neo", "core", "paths.py"))
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return str(mod.env_file())
    except Exception:  # noqa: BLE001 - no env file = live tests skip
        return ""


os.environ.setdefault(
    "NEO_TEST_DEPLOYMENT_ENV_FILE",
    _inherited_env_file(os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))))

_SESSION_DATA = tempfile.mkdtemp(prefix="neo-test-data-")
os.environ["NEO_DATA"] = _SESSION_DATA
for _k in ("NEO_STORAGE_DB", "NEO_JOBS_DIR", "NEO_APPS_ROOT", "NEO_WEB_ROOT",
           "NEO_ENV_FILE", "WORKSPACE_BASE"):
    os.environ.pop(_k, None)   # each would outrank the temp NEO_DATA
_SESSION_CREDS = tempfile.mkdtemp(prefix="neo-test-creds-")
# paths.creds_dir() reads NEO_CREDS_DIR.
os.environ["NEO_CREDS_DIR"] = _SESSION_CREDS
# Seat tokens are checked live with Anthropic on save; never from a test.
os.environ["NEO_SEAT_VALIDATE"] = "off"
os.environ["MICROSOFT_TENANT_ID"] = ""
os.environ["MICROSOFT_CLIENT_ID"] = ""
os.environ["MICROSOFT_CLIENT_SECRET"] = ""
os.environ["SLACK_BOT_TOKEN"] = "xoxb-test-conftest-placeholder"
os.environ["SLACK_APP_TOKEN"] = "xapp-test-conftest-placeholder"
os.environ["DRY_RUN_SLACK"] = "1"

# BELT AND BRACES. env_guard.assert_can_send now refuses while
# pytest is running regardless of environment, which is the real fix. This is
# the second layer: prod's login shell and every service unit export
# VULCAN_ENV=prod, and nothing here used to override it, so a plain
# `pytest` from the old runtime home inherited "prod" and the guard returned silently on
# every send path. Pin it to "test" so the suite can never again be told it is
# production. A test that needs prod semantics sets it itself via monkeypatch.
os.environ["VULCAN_ENV"] = "test"

# NO INHERITED MULTI-USER, NO INHERITED REAL PRIMARY.
# A suite started from a turn or a detached job inherits VULCAN_MULTI_USER=true.
# With it on, every Store(...) the suite (or a child it spawns) opens runs the
# boot seed, which makes the primary user below an OWNER with is_primary=1.
# That is how the fixture primary became an owner in prod's users table. The
# promotion gate runs these suites with the flag OFF, so that is the suite's
# baseline everywhere: a test that needs multi-user sets it with monkeypatch,
# on its own temp DB. Likewise an inherited primary that is not a reserved
# test mailbox (a turn's real primary) is replaced by the fixture's.
os.environ.pop("VULCAN_MULTI_USER", None)


def _reserved_test_mailbox(addr):
    d = (addr or "").rsplit("@", 1)[-1].strip().lower().rstrip(".")
    if "@" not in (addr or "") or not d:
        return False
    if any(d == r or d.endswith("." + r) for r in ("example.com", "example.net", "example.org")):
        return True
    return d.rsplit(".", 1)[-1] in ("test", "example", "invalid", "localhost")


if not _reserved_test_mailbox(os.environ.get("ECHO_PRIMARY_USER", "")):
    os.environ.pop("ECHO_PRIMARY_USER", None)

# THE TEST ORG. Org identity is deployment data now -- with
# nothing configured the code degrades to "no primary user, no domains".
# These suites were written against one org's identity, so pin it here, in
# ONE place, through the documented env overrides (setdefault: a test that
# needs a different org monkeypatches its own). Tests are not shipped
# (neo/release/EXCLUDE), so these values never reach a release.
for _k, _v in (
    ("ECHO_PRIMARY_USER", "alex@example.com"),
    ("ECHO_EMAIL_ADDRESSES", "echo@example.com"),
    ("VULCAN_ALLOWED_DOMAINS", "example.com"),
    ("ECHO_REQUESTER_DOMAINS", "example.com,example.org"),
):
    os.environ.setdefault(_k, _v)

# Default existing tests to the legacy CLI backend so the 500+
# assertions written against ``run_claude``'s subprocess behavior keep
# passing while the SDK path bakes in production. SDK-specific tests in
# test_runner_sdk.py opt-in by setting RUNNER_BACKEND=sdk on a per-test
# basis (via monkeypatch). Prod runs RUNNER_BACKEND=sdk; that's set on
# the systemd unit, not here.
os.environ.setdefault("RUNNER_BACKEND", "cli")

# Block every Slack write from the test gate. The DRY_RUN_SLACK flag is
# honored by the Slack post/update helpers (and any other helper that
# imports it). Without this, the swarm
# dispatcher's pytest gate flooded Alex's Neo DM with [Task N]
# fixture rows on every run (bugs/test-isolation-no-prod-leakage.md).
os.environ.setdefault("DRY_RUN_SLACK", "1")

# Point the test session at a fresh per-process state.db. The swarm
# dispatcher sets NEO_STATE_DB to a per-agent tempfile that
# survives across the agent's whole run; without overriding it here,
# any cross-test leakage in tables like processed_events would cause
# tests that reuse the same synthetic (channel, ts) to fail
# spuriously. A per-pytest-process tempfile keeps the ALTER TABLE +
# migration paths exercised on a real SQLite file while preventing
# state from one test run reaching the next.
_session_db = os.environ.get("NEO_TEST_STATE_DB")
if not _session_db:
    # A path that does not exist yet, so Store() creates a fresh schema
    # instead of opening an empty (no tables) sqlite file.
    _session_db = os.path.join(_SESSION_DATA, "state.db")
os.environ["NEO_STATE_DB"] = _session_db

# Slack identities have no code default any more (they are org config):
# give the suite example ids so bot.py's owner / DM / bot-uid paths are
# exercised. The swarm dispatcher may blank NEO_DM_CHANNEL; restore
# the example id then. DRY_RUN_SLACK plus the patched slack_bolt.App still
# prevent any real Slack traffic.
# Forced, not defaulted: a shell that inherited the deployment's env must not
# point the suite at a real DM / owner / bot id.
os.environ["NEO_DM_CHANNEL"] = "D0EXAMPLE01"
os.environ["ECHO_OWNER_USER_IDS"] = "UEXAMPLE01"
os.environ.pop("NEO_SLACK_BOT_USER_ID", None)
os.environ.setdefault("SLACK_BOT_USER_ID", "UEXAMPLEBOT")

import pytest  # noqa: E402
import slack_bolt  # noqa: E402


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_ai_permission: this test is about asking before anything goes to an "
        "AI company; everywhere else the person has already said yes",
    )
    config.addinivalue_line(
        "markers",
        "allow_send: this test deliberately exercises an outbound send path "
        "with a MOCKED transport; lifts the env_guard under-pytest interlock",
    )


@pytest.fixture(autouse=True)
def _everyone_agreed_to_the_ai_companies(request, monkeypatch):
    """Nothing goes to an outside AI company before the person agreed
    (neo/core/ai_consent.py). Suites about other things start after that yes;
    a test about the asking itself says ``@pytest.mark.real_ai_permission``."""
    if request.node.get_closest_marker("real_ai_permission"):
        return
    from neo.core import ai_consent
    monkeypatch.setattr(ai_consent, "allows", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def _no_test_may_start_a_release_command():
    """Fails the test even when the code under test swallowed the refusal."""
    _RELEASE_NET.take()
    yield
    if _RELEASE_NET.take():
        pytest.fail(_RELEASE_NET.MESSAGE, pytrace=False)


@pytest.fixture(autouse=True)
def _send_interlock(request, monkeypatch):
    """env_guard refuses every send while pytest runs.

    A handful of tests legitimately drive a send path to assert its REQUEST
    SHAPE, with urlopen or the Graph transport mocked out. They say so with
    ``@pytest.mark.allow_send`` -- which makes "this test touches a send path"
    greppable, instead of a bare setenv buried in a with-block. Everything
    else gets the variable actively REMOVED, so an inherited value from the
    surrounding shell can never quietly re-open the gate.
    """
    if request.node.get_closest_marker("allow_send"):
        # One switch is enough: ECHO_ALLOW_TEST_SEND fully permits a send
        # from inside pytest. Deliberately NOT also setting VULCAN_ENV=prod
        # here -- that would turn on prod-only behaviour (the web app's branch
        # guard, among others) in whatever code the marked test touches.
        monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    else:
        monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)


def _pin_session_db_migrated(org_config) -> None:
    """Classify the shared session DB as a MIGRATED install -- the deployment
    these tests are written against -- with exactly what a real migration
    writes (org_config._migrate_existing_install). Left alone, the first test
    that touches it through an explicit org_config path classifies the empty
    DB as FRESH, and every later test in the run loses the legacy primary
    user, assistant mailbox, allowed domains and allow_neo_mods (31
    order-dependent CI failures on the neo-distribution branch).
    A test that wants fresh-install semantics uses its own DB."""
    import sqlite3 as _sq
    conn = _sq.connect(_session_db, timeout=15)
    try:
        with conn:
            conn.execute(org_config._DDL)
            values = dict(org_config._migrate_existing_install(conn))
            values["_install_kind"] = "migrated"
            for k, v in values.items():
                org_config._put(conn, k, org_config.coerce(k, v)
                                if k != "_install_kind" else v, "conftest")
    finally:
        conn.close()


@pytest.fixture
def settings_there(monkeypatch):
    """Neo's settings can be read, as on every server that has started once.
    Without them no name can be checked against Neo's own, so every outside
    site is refused (org_apps._protected_hosts)."""
    from neo.core import org_config
    monkeypatch.setattr(org_config, "readable", lambda db=None: True)


@pytest.fixture(autouse=True)
def _org_config_isolated():
    """Unpin any process-wide org_config DB (a test that boots the web app
    runs configure(<its temp store>)), drop the settings cache, and re-pin the
    session DB as migrated before every test."""
    try:
        from neo.core import org_config
    except Exception:  # noqa: BLE001 — module absent on an old tree
        yield
        return
    _pin_session_db_migrated(org_config)
    org_config.configure(None)
    yield
    org_config.configure(None)


@pytest.fixture(autouse=True)
def _allow_slack_writes_per_test(monkeypatch):
    """Default per-test: re-enable Slack writes so the existing
    tests that patch urllib.request.urlopen to capture chat.postMessage
    / chat.update calls keep working — they need the helpers to actually
    reach urlopen so their fake can record the body.

    The module-level DRY_RUN_SLACK=1 set above stays in place for the
    rare case where an autouse fixture is bypassed. Tests that
    intentionally verify the DRY_RUN_SLACK gate re-set the env via
    monkeypatch.setenv inside the test body; that runs AFTER this fixture
    and overrides its delenv.
    """
    monkeypatch.delenv("DRY_RUN_SLACK", raising=False)


# --- Network-level Slack guard ---------------------------------
# Mirrors neo/channels/voice/tests/conftest.py. The fixture above deletes
# DRY_RUN_SLACK for every test (so capture-style tests can record post
# bodies via their own urlopen patches), which meant any test exercising
# a Slack-posting path WITHOUT patching urlopen hit Alex's real DM with
# the real token. This guard swallows unmocked *.slack.com requests one
# layer down and returns a fake {"ok": true} so the suite can never post
# to prod Slack regardless of env flags.

_REAL_URLOPEN = urllib.request.urlopen


class _BlockedSlackResponse:
    """Fake successful Slack Web API response for leaked (unmocked) calls."""

    status = 200

    def __init__(self):
        self.headers = email.message.Message()
        self.headers["content-type"] = "application/json;charset=utf-8"

    def read(self):
        return json.dumps(
            {"ok": True, "ts": "0.0", "channel": "DRYRUN", "messages": []}
        ).encode()

    def getcode(self):
        return 200

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# Read-only Web API methods stay allowed — they post nothing and the
# real-Slack integration tests (tests/integration/test_real_slack.py)
# depend on them. Everything else (chat.postMessage, chat.update, …)
# is a write and gets swallowed.
_SLACK_READ_METHODS = re.compile(
    r"^(auth\.test|api\.test|bots\.info|team\.info"
    r"|users\.(info|list|identity|profile\.get)"
    r"|conversations\.(history|replies|info|members|list)"
    r"|chat\.getPermalink)$"
)


def _guarded_urlopen(url, *args, **kwargs):
    target = url if isinstance(url, str) else getattr(url, "full_url", "")
    parsed = urllib.parse.urlparse(target)
    host = parsed.hostname or ""
    if host == "slack.com" or host.endswith(".slack.com"):
        method = parsed.path.rpartition("/")[2]
        if not _SLACK_READ_METHODS.match(method):
            print(
                f"[conftest] BLOCKED unmocked Slack write from test: {target}",
                file=sys.stderr,
            )
            return _BlockedSlackResponse()
    return _REAL_URLOPEN(url, *args, **kwargs)


@pytest.fixture(autouse=True)
def _block_real_slack(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _guarded_urlopen)
    # slack_sdk imports urlopen by name; patch its reference too.
    try:
        import slack_sdk.web.base_client as _bc
        monkeypatch.setattr(_bc, "urlopen", _guarded_urlopen)
    except ImportError:
        pass


_real_App_init = slack_bolt.App.__init__


def _patched_App_init(self, *args, **kwargs):
    kwargs.setdefault("token_verification_enabled", False)
    return _real_App_init(self, *args, **kwargs)


slack_bolt.App.__init__ = _patched_App_init  # type: ignore[assignment]


@pytest.fixture(autouse=True, scope="session")
def _host_isolation(tmp_path_factory):
    """G2: no test may leave this machine or touch its services.

    Socket guard (loopback/unix only) + systemctl/crontab PATH shims. The
    sanctioned live tests under neo/tests/integration/ pass through:
    the guard opens for ECHO_ALLOW_TEST_SEND (their existing knob) and for
    any test running under an integration/ directory. See
    neo/core/host_isolation.py for the incident history.
    """
    from neo.core import host_isolation
    host_isolation.install_socket_guard()
    host_isolation.install_path_shims_or_exit(
        tmp_path_factory.mktemp("host-isolation")
    )
    yield
    host_isolation.uninstall_socket_guard()
    host_isolation.uninstall_path_shims()


@pytest.fixture(autouse=True)
def _host_isolation_recheck(_host_isolation):
    """Per-test: the systemctl/crontab stand-ins must still be executable and
    first on PATH (something may strip exec bits mid-session). Repairs them,
    or aborts the whole session, never lets a test run against the real ones."""
    from neo.core import host_isolation
    host_isolation.ensure_path_shims_or_exit()
    yield


# THE ROUTER LAUNCHES NOTHING WITHOUT A PAYER: a requester with no
# seat, or a named system job, is authorised the ORG key only when one exists.
# Every test gets a FAKE, well-formed org key -- ALWAYS, never "only when the
# router finds none": a real key inherited from the environment must never
# reach a unit test (round-2 review, H). A test about the no-key case deletes
# it with monkeypatch.delenv; a live integration test resolves the
# deployment's key itself (integration/_util.py treats this one as a
# placeholder).
FAKE_ORG_KEY = "sk-ant-api03-test-fixture-not-a-real-key"


def install_fake_org_key(monkeypatch):
    """UNCONDITIONAL: whatever key the environment carried is replaced."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ORG_KEY)


@pytest.fixture(autouse=True)
def _router_has_an_org_key(monkeypatch):
    install_fake_org_key(monkeypatch)


def pytest_sessionfinish(session, exitstatus):
    """A test that tried to open a live database fails the run."""
    _LIVE_DB_GUARD.pytest_sessionfinish_hook(session)


@pytest.fixture(autouse=True)
def _no_dns_probe(monkeypatch):
    """See neo/web/tests/conftest.py: no real DNS from app create/edit."""
    monkeypatch.setenv("NEO_APP_DNS_PROBE", "0")
