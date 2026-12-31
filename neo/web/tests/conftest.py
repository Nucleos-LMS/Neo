"""Shared test guards for the web suite.

QUARANTINE THE PROMOTION LEDGER. ``tools/neo_promote.py``
appends every approval/promotion to ``<data>/web-data/promotions.jsonl`` — the
audit trail that answers "who authorized this ship?". A test in
test_selfmod_promotion.py called ``record_approval`` without redirecting that
path, so EVERY gate run (the promotion gate runs this suite) appended a fake
``approved … approver=alex@example.com`` row for a branch that never existed.
By the time it was found, 193 of the ledger's 460 rows were test fixtures.

The fixture is autouse and lives in conftest so it covers the whole suite:
the leak was not specific to the file that happened to cause it, and the next
test to import neo_promote must not be able to reintroduce it.

THE STATE DB IS QUARANTINED FOR THE SAME REASON. ``record_approval`` also
INSERTs into ``selfmod_promotions`` in ``_state_db()`` — and its default is
the REAL state DB (neo_promote's REPO used to be the hardcoded deploy
path, so even a gate worktree resolved there). The first version of this
guard wrote a live 'approved' row into the production approvals table on
every suite run, and reading the shared prod sqlite under concurrent gate
runs is what made it flake through the promotion gate. Tests that need a
state DB seed their own (the redirected path starts empty, so role checks
fail closed).
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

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
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")))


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
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")))


# A FRESH DATA DIR FOR THE WHOLE PROCESS (legacy purge). Every
# runtime path (state DB, workspaces, web data, jobs, credentials) derives
# from NEO_DATA through neo.core.paths, and its default is <repo>/.neo-data.
# No test may write there, and an inherited NEO_DATA may be a live box's, so
# this is a FORCE override, set after the live-DB guard has fixed its roots
# (so the inherited live value stays protected) and before any app code is
# imported. A test that needs its own data dir monkeypatches NEO_DATA.
_SESSION_DATA_DIR = tempfile.mkdtemp(prefix="neo-web-tests-data-")
os.environ["NEO_DATA"] = _SESSION_DATA_DIR
# Locations that override NEO_DATA one at a time: an inherited value would
# point past the temp dir, so they derive from it instead.
for _k in ("NEO_ENV_FILE", "NEO_STORAGE_DB", "WORKSPACE_BASE", "NEO_JOBS_DIR",
           "NEO_APPS_ROOT", "NEO_WEB_ROOT"):
    os.environ.pop(_k, None)
atexit.register(shutil.rmtree, _SESSION_DATA_DIR, ignore_errors=True)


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

# THE TEST ORG. Org identity is deployment data now: with
# nothing configured the code degrades to "no primary user, no domains".
# These suites were written against one org's identity, so it is pinned here,
# in ONE place, through the documented env overrides. setdefault means a test
# that needs a different org (or a fresh instance) monkeypatches its own.
# Tests are excluded from releases (neo/release/EXCLUDE), so these values
# never ship. Mirrors neo/tests/conftest.py.
for _k, _v in (
    ("ECHO_PRIMARY_USER", "alex@example.com"),
    ("ECHO_EMAIL_ADDRESSES", "neo@example.com"),
    ("VULCAN_ALLOWED_DOMAINS", "example.com"),
    ("ECHO_REQUESTER_DOMAINS", "example.com,example.org"),
):
    os.environ.setdefault(_k, _v)

# QUICK REACTIONS OFF BY DEFAULT IN TESTS. Every message POST
# and reaction toggle would otherwise start a daemon thread that calls the
# fast model (a real API call wherever a key is present) and may write a
# reaction row while a test is asserting. test_quick_react.py turns it back
# on per test with a fake model.
os.environ["NEO_QUICK_REACT"] = "0"

# THE STATE DB IS QUARANTINED FOR THE WHOLE PROCESS, not just per test.
# The autouse fixture below redirects
# NEO_STATE_DB only while a test body runs; anything that opens a Store
# at import/collection time, or outside a fixture, fell through to the
# default state DB. In a worktree that is a scratch file. In the DEPLOYED
# tree it is prod's database: a web-suite run there
# opened it with the ECHO_PRIMARY_USER pinned above, and Store's boot seed
# wrote ``alex@example.com`` into prod as role=owner, is_primary=1. It then
# received every selfmod approval notice. Unconditional (not setdefault): an
# inherited NEO_STATE_DB may itself be the live path.
_SESSION_STATE_DIR = tempfile.mkdtemp(prefix="neo-web-tests-state-")
os.environ["NEO_STATE_DB"] = os.path.join(_SESSION_STATE_DIR, "state.db")
# /tmp has filled the disk with leaked test sqlite files before; clean up.
atexit.register(shutil.rmtree, _SESSION_STATE_DIR, ignore_errors=True)
# The persisted draft-trail cache (api._trail_disk_path) holds mail content;
# a test must never write the runtime home's copy. Unconditional, like above.
os.environ["NEO_TRAIL_CACHE_DB"] = os.path.join(_SESSION_STATE_DIR, "trail_cache.db")

# SEAT TOKENS ARE SEALED WITH THE VAULT KEY and checked live with Anthropic
# on save. Neither may reach anything real from a test: the
# credentials dir is a temp dir (so a seal never reads or creates a key in a
# live credentials directory) and the live check is off. Unconditional, like
# the state DB above — an inherited value may be the live path. A test that
# exercises the live check injects its own fake ``post``.
_SESSION_CREDS_DIR = tempfile.mkdtemp(prefix="neo-web-tests-creds-")
os.environ["NEO_CREDS_DIR"] = _SESSION_CREDS_DIR
os.environ["NEO_SEAT_VALIDATE"] = "off"
atexit.register(shutil.rmtree, _SESSION_CREDS_DIR, ignore_errors=True)

import pytest


# THE STALL WATCHDOG IS OFF IN TESTS UNLESS A TEST ASKS FOR IT.
# create_app() arms a daemon thread that os._exit(1)s the PROCESS
# when its event-loop beat is stale for VULCAN_WATCHDOG_STALL_SECS (120). In
# prod that process is the web server; under pytest it is pytest. Two nested
# TestClients on one app in test_tts_stream.py orphaned a sentry, and ~120s
# later the full suite died at 98% with exit 1 and NO summary line, every run,
# pinned on whatever test happened to be running (test_voice_hooks). Set at
# import, not in a fixture, so module- and session-scoped apps are covered.
# A test about the watchdog opts back in with
# monkeypatch.setenv("VULCAN_WATCHDOG_STALL_SECS", "120") (test_stall_watchdog).
os.environ["VULCAN_WATCHDOG_STALL_SECS"] = "0"


def _armed_stall_sentries():
    mod = sys.modules.get("neo.web.app")
    fn = getattr(mod, "armed_stall_sentries", None) if mod is not None else None
    return fn() if fn is not None else []


@pytest.fixture(autouse=True)
def _no_test_may_leave_a_stall_sentry_armed():
    """A sentry that outlives its test kills the whole run ~120s later, far
    from the cause. Fail the test that left it, and stand it down so the
    rest of the suite still reaches its summary."""
    before = {id(ev) for ev, _ in _armed_stall_sentries()}
    yield
    leaked = [(ev, th) for ev, th in _armed_stall_sentries() if id(ev) not in before]
    for ev, _ in leaked:
        ev.set()
    if leaked:
        pytest.fail(
            f"{len(leaked)} stall-watchdog sentry(ies) still armed after this test: "
            "an app's startup ran without its shutdown (exit every TestClient "
            "context; don't open two lifespans on one app). Left armed, it "
            "os._exit(1)s pytest ~VULCAN_WATCHDOG_STALL_SECS later.",
            pytrace=False,
        )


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


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_ai_permission: this test is about asking before anything goes to an "
        "AI company; everywhere else the person has already said yes",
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
def _computers_need_no_token(monkeypatch):
    """Most device tests describe a computer in one line, without the token its
    app sends. What Neo does without the setting: test_desktop_cdp_token.py."""
    monkeypatch.setenv("NEO_ALLOW_OLD_DESKTOP", "true")


@pytest.fixture(autouse=True)
def _router_has_an_org_key(monkeypatch):
    install_fake_org_key(monkeypatch)



@pytest.fixture(autouse=True)
def _default_store_exists(tmp_path, monkeypatch):
    """Prod always has a state.db; the router refuses without one
    (store_unavailable: no identity check, no ledger). The quarantined
    default path below is created EMPTY on first open, like a fresh install
    -- no users, so a named requester is still unknown_requester. A test
    about the outage patches open_default_store to return None itself."""
    from neo.core import storage as _st
    real = _st.open_default_store

    def _open():
        db = _st.default_state_db()
        if str(db).endswith("state-quarantine.db") and not os.path.exists(db):
            try:
                _st.Store(Path(db))
            except Exception:  # noqa: BLE001
                pass
        return real()

    monkeypatch.setattr(_st, "open_default_store", _open)


@pytest.fixture(autouse=True)
def _quarantine_browser_broker(tmp_path, monkeypatch):
    """No test may write the real browser-broker state: leases,
    tabs and script blocks go to a per-test directory."""
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "browser-broker"))


@pytest.fixture(autouse=True)
def _quarantine_promotion_ledger(tmp_path, monkeypatch):
    """No test may write to the real promotion ledger.

    Env covers a module imported (or reloaded) after this runs; setattr covers
    one already imported, whose module-level paths were bound at import time.
    A test that sets its own paths still wins — its fixture runs after this.
    """
    audit = tmp_path / "promotions-quarantine.jsonl"
    fallback = tmp_path / "promotions-quarantine-fallback.jsonl"
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(audit))
    monkeypatch.setenv("ECHO_PROMOTE_LOG_FALLBACK", str(fallback))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state-quarantine.db"))
    mod = sys.modules.get("neo_promote")
    if mod is not None:
        monkeypatch.setattr(mod, "AUDIT_LOG", audit, raising=False)
        monkeypatch.setattr(mod, "AUDIT_FALLBACK", fallback, raising=False)


@pytest.fixture(autouse=True)
def _no_test_may_take_the_boxs_suite_slot(tmp_path, monkeypatch):
    """And no test may queue on the REAL suite slot.

    ``_failures_at`` now holds a box-wide lock so that concurrent gates run
    their suites one at a time. Several tests here call ``_failures_at`` with
    ``subprocess.run`` stubbed — they measure nothing, but without this they
    would reach for the live lock, and the default wait is an hour. The gate
    runs this suite WHILE HOLDING that lock, so a test that waits on it waits
    on its own parent: the deadlock, rebuilt.

    The baseline cache is redirected for the same reason, one step milder: a
    test writing there would hand a real gate a fabricated answer about which
    tests fail on the deploy commit.

    THE DEPLOY LOCK IS QUARANTINED HERE TOO, and that one was already biting:
    most tests redirect ``LOCK_PATH`` themselves, but the ones that forget
    reach the box-wide promote lock under /var/tmp — the REAL one. Caught in the act on
    A manual run of this file sat at 0.64s of CPU over 3m46s,
    blocked in ``promote()``'s queue loop with fd 11 open on that path while
    a live promotion of selfmod/author-fidelity held it. It looked exactly
    like CPU starvation and was nothing of the kind. A suite must not depend
    on whether the box happens to be shipping something.
    """
    lock = tmp_path / "suite-slot-quarantine.lock"
    cache = tmp_path / "baseline-cache-quarantine"
    deploy_lock = tmp_path / "deploy-lock-quarantine.lock"
    # Same quarantine, one directory further: the per-leg logs default to a
    # shared /var/tmp path, so without this every run of this file — in every
    # worktree, and inside the gate itself — would drop files there. This box
    # has had root filled twice in October by exactly that shape.
    leg_logs = tmp_path / "leg-logs-quarantine"
    monkeypatch.setenv("ECHO_PROMOTE_TEST_LOCK", str(lock))
    monkeypatch.setenv("ECHO_PROMOTE_TEST_QUEUE_MAX", "10")
    monkeypatch.setenv("ECHO_PROMOTE_BASELINE_CACHE", str(cache))
    monkeypatch.setenv("ECHO_PROMOTE_LEG_LOGS", str(leg_logs))
    monkeypatch.setenv("ECHO_PROMOTE_LOCK", str(deploy_lock))
    monkeypatch.setenv("ECHO_PROMOTE_QUEUE_MAX", "10")
    mod = sys.modules.get("neo_promote")
    if mod is not None:
        monkeypatch.setattr(mod, "TEST_LOCK_PATH", lock, raising=False)
        monkeypatch.setattr(mod, "TEST_QUEUE_MAX_SECS", 10, raising=False)
        monkeypatch.setattr(mod, "BASELINE_CACHE_DIR", cache, raising=False)
        monkeypatch.setattr(mod, "LEG_LOG_DIR", leg_logs, raising=False)
        monkeypatch.setattr(mod, "LOCK_PATH", deploy_lock, raising=False)
        monkeypatch.setattr(mod, "QUEUE_MAX_SECS", 10, raising=False)


@pytest.fixture(autouse=True)
def _no_test_may_probe_the_live_box(monkeypatch):
    """And no test may ask the REAL Neo whether it is healthy.

    ``neo_promote._healthy()`` is a live ``urllib`` GET of ``/healthz``,
    polled for up to 20s. One test in test_selfmod_promotion.py reached the
    restart path without stubbing it, so it was silently asserting that prod
    was up and answering fast — and the promotion gate runs this suite TWICE,
    on the very box being probed. It failed on a candidate branch, passed on
    the deploy branch, and refused a change that had nothing to do with it.

    Same shape as the ledger quarantine above: point it somewhere that cannot
    be the real box. A test that stubs ``_healthy`` never reaches this; a test
    that forgets now fails the same way every time, with the fix in the
    refusal text, instead of depending on how busy the machine is.
    """
    monkeypatch.setenv("ECHO_HEALTH_URL", "http://127.0.0.1:1/healthz")
    mod = sys.modules.get("neo_promote")
    if mod is not None:
        monkeypatch.setattr(mod, "HEALTH_URL", "http://127.0.0.1:1/healthz",
                            raising=False)


@pytest.fixture(autouse=True)
def _tenant_scope_strict_in_ci(monkeypatch):
    """CI runs with tenant-scope enforcement set to "raise".

    Deployments default to "warn" — an unclassified delegation logs and still
    returns data, because fail-closing a live request path on a classification
    mistake is worse than the leak it is guarding. CI has the opposite
    tradeoff: a method that reaches the request surface unclassified should
    stop the build, not write a line into a log nobody reads. So the suite is
    strict and the boxes are not, and the staging soak is what closes the gap
    between them.

    A test that is specifically ABOUT warn mode sets the variable itself; its
    monkeypatch runs after this one and wins.
    """
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")


def pytest_sessionfinish(session, exitstatus):
    """Hand this run's tmpdir tree back when nothing failed.

    pytest retains the last THREE runs' tmpdirs by default, and this suite's
    fixtures write real sqlite databases into them. Three runs is therefore
    gigabytes, not megabytes: at one point /tmp/pytest-of-* had reached
    5.2 GB and filled this box's root filesystem to 100% with 29 MB free,
    which is a production outage wearing a test artifact's clothes.

    A passing run's tmpdir holds nothing anyone will ever read, so it goes.
    A FAILING run's might be the only copy of the state that broke, so it
    stays and pytest's own three-run retention keeps bounding it.

    Only ever this session's OWN basetemp. Sibling runs under
    /tmp/pytest-of-<user> are not ours to judge: the promotion gate runs this
    same suite concurrently, and deleting the tree out from under a live run
    would fail it for reasons that have nothing to do with the code.
    """
    # A live-DB attempt fails the run and keeps its tmpdir.
    _LIVE_DB_GUARD.pytest_sessionfinish_hook(session)
    if exitstatus != 0 or session.exitstatus != 0 or getattr(session, "testsfailed", 0):
        return
    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is None:                      # -p no:tmp_path, or a future rename
        return
    try:
        base = factory.getbasetemp()
    except Exception:                        # never fail a green run on cleanup
        return
    # Belt and braces: only remove something that actually looks like a
    # pytest basetemp, so a surprising factory can't point rmtree at a home
    # directory.
    base = Path(base)
    if base.is_dir() and not base.is_symlink() and base.name.startswith("pytest-"):
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(autouse=True)
def _unpin_org_config_db():
    """create_app() pins org_config's default DB to its store
    (org_config.configure) for the whole process. Without this a test that
    builds an app leaves every later org_config read on its tmp DB, and an
    unrelated test far down the run sees another test's (empty) org."""
    yield
    try:
        from neo.core import org_config as _oc
        _oc.configure(None)
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _no_upload_free_space_floor(monkeypatch):
    """The upload free-space rule measures the REAL volume under tmp_path. A CI
    runner or a crowded gate box can sit below it, which turned every upload
    test into a "server low on disk space" refusal there and nowhere else. Keep
    nothing free for the suite; the rule's own tests set it and fake the disk."""
    from neo.core import storage_settings
    monkeypatch.setitem(storage_settings.SHIPPED, "keep_free", "0 GB")
    storage_settings.forget()


@pytest.fixture(autouse=True, scope="session")
def _job_folders_apart(tmp_path_factory):
    """Jobs a test starts get their temporary folder here, not in the /tmp the
    machine's real jobs use."""
    had = os.environ.get("NEO_SCRATCH_DIR")
    os.environ["NEO_SCRATCH_DIR"] = str(tmp_path_factory.mktemp("job-scratch"))
    yield
    if had is None:
        os.environ.pop("NEO_SCRATCH_DIR", None)
    else:
        os.environ["NEO_SCRATCH_DIR"] = had


@pytest.fixture(autouse=True)
def _pin_vulcan_env(monkeypatch):
    """The suite is never production.

    ``VULCAN_ENV=prod`` is exported in prod's login shell and on every
    ``neo-*.service``; nothing here overrode it, so the guard in
    ``neo/core/env_guard.py`` -- whose only condition was ``VULCAN_ENV ==
    "prod"`` -- returned silently for every send path under pytest. The real
    fix is the under-test interlock in that module; this is the second layer.

    A test that needs prod semantics re-sets the var itself; its monkeypatch
    runs after this one and wins.
    """
    monkeypatch.setenv("VULCAN_ENV", "test")


@pytest.fixture(autouse=True, scope="session")
def _host_isolation(tmp_path_factory):
    """G2: no test may leave this machine or touch its services.

    env_guard blocks the send paths that call it; this blocks everything
    else — raw sockets to non-loopback hosts and the systemctl/crontab
    binaries — for the path nobody declared. Deliberately live tests keep
    working: integration/ suites and ECHO_ALLOW_TEST_NET/ECHO_ALLOW_TEST_SEND
    pass through (checked at connect time, so monkeypatch.setenv composes).
    See neo/core/host_isolation.py for the incident history.
    """
    root = Path(__file__).resolve().parents[3]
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


@pytest.fixture
def settings_there(monkeypatch):
    """Neo's settings can be read, as on every server that has started once.
    Without them no name can be checked against Neo's own, so every outside
    site is refused (org_apps._protected_hosts)."""
    from neo.core import org_config
    monkeypatch.setattr(org_config, "readable", lambda db=None: True)


@pytest.fixture(autouse=True)
def _org_config_isolated():
    """org_config pins a process-wide DB at app boot (configure()) and caches
    reads for a few seconds; neither may leak from one test into the next."""
    try:
        from neo.core import org_config
    except Exception:  # noqa: BLE001 — module absent on an old tree
        yield
        return
    org_config.configure(None)
    yield
    org_config.configure(None)


# Legacy single-user rows carry the bare legacy author label (``LEGACY_PRIMARY_AUTHOR``) — a PRODUCT
# sentinel (neo/web/routes/tasks.py ``_author_display_name``,
# neo/core/thread_context.py ``feed_author``), not a fixture name. Such rows
# render as the owner only when the primary's first name matches that handle,
# which is true on the one deployment that has them. Tests that pin that
# back-compat use this fixture instead of baking the org's address in.
from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR as _LEGACY_AUTHOR  # noqa: E402

LEGACY_SINGLE_USER_PRIMARY = f"{_LEGACY_AUTHOR}@example.com"
LEGACY_SINGLE_USER_LABEL = _LEGACY_AUTHOR.capitalize()


@pytest.fixture()
def legacy_single_user_primary(monkeypatch):
    monkeypatch.delenv("NEO_PRIMARY_USER", raising=False)
    monkeypatch.setenv("ECHO_PRIMARY_USER", LEGACY_SINGLE_USER_PRIMARY)
    return LEGACY_SINGLE_USER_PRIMARY


@pytest.fixture(autouse=True)
def _home_cache_isolated():
    """The /api/home per-viewer cache (neo_aggregator._HOME_CACHE) is
    process-wide. Tests stub ``home_summary`` with different behaviour per
    test (a hang, a failure), so a summary cached by an earlier test for the
    same viewer would be served instead of exercising the stub. Each test
    starts and ends with an empty cache."""
    try:
        from neo.web import neo_aggregator as _agg
    except Exception:  # noqa: BLE001 - a suite that can't import it doesn't need it
        yield
        return
    getattr(_agg, "_HOME_CACHE", {}).clear()
    yield
    getattr(_agg, "_HOME_CACHE", {}).clear()


@pytest.fixture(autouse=True)
def _no_dns_probe(monkeypatch):
    """App create/edit probes DNS for login_url & co (org_apps.
    unresolvable_urls). No test may hit a real resolver, and most fixtures use
    made-up hosts, so the probe is off suite-wide; a test that exercises it
    sets NEO_APP_DNS_PROBE=1 and patches ``org_apps.resolve_host`` itself."""
    monkeypatch.setenv("NEO_APP_DNS_PROBE", "0")


@pytest.fixture(autouse=True)
def _logo_search_ends_with_its_test(monkeypatch):
    """The apps list looks for missing logos in a thread nobody waits for
    (org_logos.warm_async). Left running, it opens a TLS context, which reads
    the environment in C, while the next test's monkeypatch adds variables to
    it. The C library allows no such thing: Python dies with a segmentation
    fault, in whatever test comes next. So wait for it here, before
    ``monkeypatch`` (asked for above, so undone after this) puts the
    environment back."""
    yield
    for t in threading.enumerate():
        if t.name == "logo-warm":
            t.join(30)
            assert not t.is_alive(), "a logo search is still running after 30 s"


@pytest.fixture
def sandbox_user(monkeypatch):
    """The dedicated app-run user EXISTS, as it does on every real box.

    App runs fail closed without it (app_runner.run_user), and a
    CI runner has no ``neo-apps`` account. Tests that drive a run opt in with
    ``pytestmark = pytest.mark.usefixtures("sandbox_user")``; the refusal path
    itself is pinned in test_redteam_delta_fixes.py, which never opts in."""
    # ``nobody`` exists on every Linux box (GitHub runners included) and is
    # neither the service user nor root, so run_user() calls it dedicated.
    # Set in the ENV too: several of these tests importlib.reload(app_runner),
    # which re-reads RUN_USER and would drop a plain attribute patch.
    monkeypatch.delenv("ECHO_APP_RUN_USER", raising=False)
    monkeypatch.setenv("NEO_APP_RUN_USER", "nobody")
    from neo.domain import app_runner as _ar
    monkeypatch.setattr(_ar, "RUN_USER", "nobody")


@pytest.fixture(autouse=True)
def _nobody_has_looked_yet():
    """What each person last saw is kept in the server's memory by task number
    and card, and every test starts at task 1: begin as a fresh server does."""
    seen = sys.modules.get("neo.web.card_seen")
    if seen is not None:
        for kept in (seen._FILES, seen._CARDS, seen._LIVE):
            kept.clear()
