"""Pytest configuration for the phone agent suite.

Adds a `--run-e2e` flag that gates tests marked `e2e_phone` — those tests
place real Twilio outbound calls to the owner phone number and would ring
the configured phone every time the suite runs. Default smoke runs skip them.

Opt in:
    python3 -m pytest tests/ --run-e2e -v
"""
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


import pytest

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
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")))

# --- Test-isolation bootstrap (bugs/test-isolation-no-prod-leakage.md) -----
# Must run BEFORE any test file imports bg_task_runner / storage / auth,
# otherwise the modules cache prod values for DB_PATH, _SLACK_WRITES_ENABLED,
# VOICE_TEST_MODE. Pytest loads this conftest at collection time, which is
# before test-file imports.
#
# 1. DRY_RUN_SLACK=1 — bg_task_runner's chat.postMessage / chat.update
#    helpers no-op + log instead of hitting Slack's API. Without this, a
#    test that imported bg_task_runner with a real SLACK_BOT_TOKEN in env
#    (loaded via test-file load_dotenv) would post fixture-shape rows to
#    the primary user's prod DM.
# 2. NEO_STATE_DB=<tempfile> — bg_task_runner's Store(DB_PATH) opens
#    THIS file instead of the live state.db. Per-pytest-
#    process tempfile keeps each test run isolated and prevents the
#    prod state.db from accumulating orphan rows like the
#    20+ orphan tasks the ticket cleans up.
# 3. VOICE_TEST_MODE=1 — auth.authenticate_inbound_call's L0 guard accepts
#    synthetic CAtest_* CallSids that pytest fixtures generate. Production
#    never sets this; pytest does.
os.environ.setdefault("DRY_RUN_SLACK", "1")

# BELT AND BRACES. env_guard.assert_can_send now refuses while
# pytest is running regardless of environment, which is the real fix. This is
# the second layer: prod's login shell and every echo-*.service export
# VULCAN_ENV=prod, and nothing here used to override it, so a plain
# running pytest from an ordinary prod shell inherited "prod" and the guard
# returned silently on every send path. Pin it to "test" so the suite can
# never be told it is production. A test that needs prod semantics sets it
# itself via monkeypatch.
os.environ["VULCAN_ENV"] = "test"
# No inherited multi-user: with it on, every Store the
# suite opens seeds the primary user as an OWNER. The gate runs with it off.
os.environ.pop("VULCAN_MULTI_USER", None)
os.environ.setdefault("VOICE_TEST_MODE", "1")
# 4. SLACK_BOT_TOKEN / NEO_DM_CHANNEL — bg_task_runner caches both at
#    import time (module globals). On a clean CI runner neither is set, so the
#    cached token is "" and _fetch_thread_history_for_prompt early-returns "",
#    failing test_bg_task_history. (Passes on the VPS only because a real token
#    is in the shell env.) Set fakes HERE, before any test imports
#    bg_task_runner — the test's own setdefault runs too late if the module was
#    already imported. DRY_RUN_SLACK=1 above still blocks real Slack writes.
os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-token")
os.environ.setdefault("NEO_DM_CHANNEL", "DEXAMPLE01")
if not os.environ.get("NEO_STATE_DB"):
    _fd, _session_db = tempfile.mkstemp(
        prefix="neo-voice-tests-", suffix=".db",
    )
    os.close(_fd)
    try:
        os.unlink(_session_db)
    except OSError:
        pass
    os.environ["NEO_STATE_DB"] = _session_db


@pytest.fixture(autouse=True)
def _allow_slack_writes_per_test(monkeypatch):
    """Default per-test: re-enable Slack writes so the 100+ existing
    tests that patch urllib.request.urlopen to capture chat.postMessage /
    chat.update calls keep working — they need the helpers to actually
    reach urlopen so their fake can record the body.

    The module-level DRY_RUN_SLACK=1 set above stays in place for tests
    that don't trigger this fixture (e.g. tests that don't accept the
    monkeypatch fixture explicitly OR don't use any fixture at all — none
    of those exist today, but the constant remains the documented
    default).

    Tests that intentionally verify the DRY_RUN_SLACK gate (the four
    test_dry_run_slack_blocks_post.* cases added for
    bugs/test-isolation-no-prod-leakage.md) re-set the env via
    monkeypatch.setenv inside the test body; that runs AFTER this fixture
    and overrides its delenv.
    """
    monkeypatch.delenv("DRY_RUN_SLACK", raising=False)


# --- Network-level Slack guard ---------------------------------
# The _allow_slack_writes_per_test fixture above deletes DRY_RUN_SLACK for
# EVERY test so that tests which patch urllib.request.urlopen can capture
# post bodies. Side effect: any test that exercises a Slack-posting path
# WITHOUT patching urlopen posted to the real primary DM with the real token —
# every `pytest tests/` run spammed "[Task N] (working on it …)" rows
# (bugs/test-isolation-no-prod-leakage.md).
#
# This guard closes the hole one layer down: an autouse fixture replaces
# urlopen with a wrapper that swallows any request to *.slack.com and
# returns a fake `{"ok": true}` response. Tests that patch urlopen
# themselves override the wrapper inside their bodies, so the 100+
# capture-style tests are unaffected. Non-Slack URLs pass through.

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


# Read-only Web API methods stay allowed — they post nothing visible.
# Everything else (chat.postMessage, chat.update, …) is a write and
# gets swallowed.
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


def pytest_addoption(parser):
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="run e2e_phone tests that place real Twilio outbound calls (rings the configured test phone)",
    )
    parser.addoption(
        "--run-loopback-sip",
        action="store_true",
        default=False,
        help=(
            "run loopback_sip tests that drive a headless baresip and "
            "ask Twilio to dial it via SIP (no PSTN, no phone ring)"
        ),
    )
    parser.addoption(
        "--run-loopback-browser",
        action="store_true",
        default=False,
        help=(
            "run loopback_browser tests that drive a headless Chromium "
            "Twilio Voice JS client (no PSTN, no phone ring)"
        ),
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "e2e_phone: live Twilio call test — rings the owner phone number. Opt-in via --run-e2e.",
    )
    config.addinivalue_line(
        "markers",
        "loopback_sip: SIP loopback test using baresip. Opt-in via --run-loopback-sip.",
    )
    config.addinivalue_line(
        "markers",
        "loopback_browser: headless-browser Twilio loopback test. Opt-in via --run-loopback-browser.",
    )


def pytest_collection_modifyitems(config, items):
    skip_e2e = pytest.mark.skip(reason="e2e_phone test — opt in with --run-e2e")
    skip_loopback = pytest.mark.skip(
        reason="loopback_sip test — opt in with --run-loopback-sip"
    )
    skip_loopback_browser = pytest.mark.skip(
        reason="loopback_browser test — opt in with --run-loopback-browser"
    )
    run_e2e = config.getoption("--run-e2e")
    run_loopback = config.getoption("--run-loopback-sip")
    run_loopback_browser = config.getoption("--run-loopback-browser")
    for item in items:
        if "e2e_phone" in item.keywords and not run_e2e:
            item.add_marker(skip_e2e)
        if "loopback_sip" in item.keywords and not run_loopback:
            item.add_marker(skip_loopback)
        if "loopback_browser" in item.keywords and not run_loopback_browser:
            item.add_marker(skip_loopback_browser)


@pytest.fixture(autouse=True, scope="session")
def _host_isolation(request, tmp_path_factory):
    """G2: no test may leave this machine or touch its services.

    Socket guard (loopback/unix only) + systemctl/crontab PATH shims; see
    neo/core/host_isolation.py. The e2e/loopback opt-in runs place REAL
    Twilio calls and drive real transports — when any of those flags is on,
    this fixture installs nothing, because the operator asked for live.
    """
    from pathlib import Path as _Path
    for flag in ("--run-e2e", "--run-loopback-sip", "--run-loopback-browser"):
        try:
            if request.config.getoption(flag):
                yield
                return
        except ValueError:
            continue
    root = _Path(__file__).resolve().parents[3]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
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


def pytest_sessionfinish(session, exitstatus):
    """A test that tried to open a live database fails the run."""
    _LIVE_DB_GUARD.pytest_sessionfinish_hook(session)
