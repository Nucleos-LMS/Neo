"""Pin every entry-point -> submodule call so a silent revert can't ship green.

The bug class this closes (a real instance): a submodule
(`triage_readai`) is built and unit-tested in isolation; the entry point
(`triage.main`) is wired to call it; a later merge/rebase/stash-pop silently
reverts the wiring. The submodule's own tests still pass -- they don't know
they're now an unreached island -- and CI stays green while the feature is
gone. (PR #59's triage.py changes were reverted by a stash-pop conflict
resolution; all 9 triage_readai unit tests passed, but the 4:10pm PT triage
had no Read.AI integration and reported "MCP unavailable this run".)

WIRING below is the registry of call-graph contracts. Each row says "this
entry-point MUST reach this target function". The single parametrized test
runs the ACTUAL production entry path with every external dep stubbed to a
cheap neutral value, spies the target, and asserts the call happened. If a
row fails, a previously-shipped wiring has been severed -- the failure
message names the exact edge and the originating PR.

Hermetic: no network, no real Claude subprocess, no real Slack/Gmail/Calendar.
The only state touched is the per-process temp NEO_STATE_DB that conftest
already provisions (SQLite, local). We do NOT modify entry-point code to make
it testable -- main() is invoked exactly as systemd invokes it; only its
dependencies are monkeypatched.

ADDING A ROW: any PR that adds a new submodule called from an entry-point MUST
append a (entry, target, why) row here in the same commit (see README Testing).
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Purge cached neo.web modules so a newly-added route resolves against this
# tree, not a copy some earlier test in the session imported from elsewhere.
for _mod in list(sys.modules):
    if _mod == "neo.web" or _mod.startswith("neo.web."):
        del sys.modules[_mod]


# ---------------------------------------------------------------------------
# (entry_path, target_path, why)
#   entry_path:  dotted import path to the function CI/systemd invokes,
#                e.g. "neo.domain.triage:main"
#   target_path: dotted import path to the function that must be reached,
#                e.g. "neo.domain.app_plugins.readai.followups:scan_readai_followups"
#   why:         PR # / one-line reason this wiring exists
#
# _resolve() imports the full dotted path, which is the same module object
# the entry point actually uses. That single identity is what makes the spy
# land on the reference main() looks up at call time.
# ---------------------------------------------------------------------------
WIRING = [
    # --- triage.main (the triage timer fires this hourly) ---
    ("neo.domain.triage:main",
     "neo.domain.app_plugins.readai.followups:scan_readai_followups",
     "PR #59 — Read.AI follow-up surfacing (THE bug: stash-pop reverted this; "
     "triage ran with no Read.AI scan and reported 'MCP unavailable')"),

    ("neo.domain.triage:main",
     "neo.domain.triage:_run_and_post_meeting_followups",
     "PR #59 — the Read.AI scan wrapper must fire every weekday triage; "
     "the reverted stash dropped both this helper and its call from main"),

    ("neo.domain.triage:main",
     "neo.domain.triage:_fetch_calendar_events_next_7_days",
     "PR #59 — calendar gap detection feeds the Read.AI scan (private helper, "
     "still pinned because the revert dropped it too)"),

    ("neo.domain.triage:main",
     "neo.domain.app_plugins.readai.client:ReadAIClient",
     "PR #58 — local cross-call Read.AI search/cache client; this is the "
     "'local cache path' that the revert left unreached"),

    ("neo.domain.triage:main",
     "neo.domain.triage:_count_unread_recent_emails",
     "pre-flight inbox gate — skip the model spawn when the inbox is quiet"),

    ("neo.domain.triage:main",
     "neo.core.runner:run_claude",
     "core — triage spawns its Claude session via runner.run_claude "
     "(bound into triage via `from runner import run_claude`)"),

    # --- neo.web.app.create_app (FastAPI factory; the web service) --
    ("neo.web.app:create_app",
     "neo.web.routes.integrations:register_router",
     "ticket integrations-dashboard — pins the /integrations router "
     "include so a future refactor that drops the call from create_app is "
     "caught (the dashboard is the only way to see/act on tokens without SSH; "
     "silently un-mounting it would re-introduce the ssh-and-ls workflow)"),

    ("neo.web.app:create_app",
     "neo.web.routes.pwa:register_router",
     "ticket cross-platform-pwa-then-native — pins the PWA router "
     "(/sw.js, /offline, /push/subscribe) so a silent revert can't drop the "
     "service worker endpoint and brick every installed home-screen icon"),

    ("neo.web.app:create_app",
     "neo.web.routes.notion:register_router",
     "ticket notion-oauth-wire-up — pins the Notion OAuth router "
     "(/auth/notion/start, /auth/notion/callback). Dropping this re-introduces "
     "the 'No Notion token on disk' failure mode the wrapper rewrite exists "
     "to fix; the route is the only in-band path to mint a workspace token"),

    ("neo.web.app:create_app",
     "neo.web.routes.github:register_router",
     "GitHub App install flow (/auth/github/start, /auth/github/callback) — "
     "the click-through replacement for the rotated-by-hand PAT. Dropping "
     "this silently removes the only in-band way to (re)connect GitHub; the "
     "broker (neo/domain/github_app.py) would then fail with GithubDisabled "
     "on every runner call"),

    ("neo.web.app:create_app",
     "neo.web.routes.app_auth:register_router",
     "Generic record-driven OAuth (/auth/<slug>/start; auth_router delegates "
     "/auth/<slug>/callback) — since 2026-11-26 the ONLY in-band way to grant "
     "Neo a Slack user token (xoxp), Slack being a kind='oauth' app record. "
     "Dropping this leaves slack_api's search/DM reads permanently on "
     "not_allowed_token_type (bot token can't search)"),

    ("neo.web.app:create_app",
     "neo.web.routes.files:register_router",
     "ticket echo-object-architecture — pins the unified /files "
     "view (Drive + SharePoint + OneDrive + Notion). Dropping this re-"
     "introduces the source-tab UX Alex explicitly rejected: file source "
     "should be a chip on /files, not its own destination"),

    ("neo.web.app:create_app",
     "neo.web.routes.skills:register_router",
     "ticket echo-object-architecture — pins /skills + the toggle "
     "endpoint. The toggle is the ONLY way Alex controls per-skill access "
     "without revoking the underlying integration; silently dropping this "
     "router would re-introduce the all-or-nothing /integrations workflow"),

    ("neo.web.app:create_app",
     "neo.web.routes.home:register_router",
     "ticket echo-object-architecture — pins the / (Home) "
     "dashboard. Neo is the product; Home is the front door. Dropping "
     "this router collapses authed traffic back into a bare /tasks list "
     "and loses the at-a-glance feed the ticket spec'd"),

    ("neo.web.app:create_app",
     "neo.web.routes.tasks:register_router",
     "ticket task-chat-detail-view — pins the tasks router (incl. the "
     "/tasks/{n} chat detail view, composer POST, polling endpoint, draft-send "
     "and action-confirm handlers) so a silent revert can't drop the web app as a "
     "first-class input surface and quietly fall back to Slack-only"),

    ("neo.web.app:create_app",
     "neo.web.routes.api:register_router",
     "JSON /api layer for the Neo chat surface (React UI data layer) — pins "
     "the /api router include so a silent revert can't strand the React "
     "production UI with no backend to talk to. The /api endpoints mirror the "
     "tasks router's chat endpoints one-for-one in JSON"),
]


# ---------------------------------------------------------------------------
# Non-parametrized wiring pins
# ---------------------------------------------------------------------------
#
# Some entry points (bot._process, on_reaction_added, etc.) can't be invoked
# with neutral args via the parametrized harness — they have multi-arg
# signatures and branch out into the live Slack event loop. For those, pin
# the wiring with explicit assertions below. Keeping them in this file
# keeps the "anti-stash-pop" contract in one place.

def test_bot_dm_handler_wired_to_recall_summary_post():
    """Pin the bot.py -> recall_summary.recall_summary_post wiring.

    Real failure being addressed (task-recall-summary-in-new-thread):
    when topic_router matches a new DM to an existing
    thread, the bot MUST call recall_summary_post to (a) post a Haiku
    summary in the new thread, (b) post a back-link in the old thread,
    and (c) preserve the old_thread_ts in thread_recall_history. A silent
    revert of this wiring would re-introduce the redirect-into-old-thread
    default Alex explicitly rejected (the 50-200+ message scrollback
    problem the ticket exists to fix).

    What this test catches:
      * `from recall_summary import recall_summary_post` removed from bot.py
      * `bot.recall_summary_post` symbol shadowed / re-bound
      * recall_summary module deleted

    What this test does NOT catch (intentional — covered by
    test_recall_summary.py):
      * recall_summary_post's internal behavior
      * The conditional branch in _process actually calling it
    """
    from neo.channels.slack import bot
    from neo.core import recall_summary
    # The import binding must be live on bot's module. A stash-pop that
    # reverted the import line would fail this assertion immediately.
    assert hasattr(bot, "recall_summary_post"), (
        "bot.py must import recall_summary_post; the redirect-to-old-thread "
        "behavior has likely been re-introduced"
    )
    # And bot.recall_summary_post must be the SAME object as
    # recall_summary.recall_summary_post — guards against a later refactor
    # that re-binds the name to a stub.
    assert bot.recall_summary_post is recall_summary.recall_summary_post, (
        "neo.channels.slack.bot.recall_summary_post must be the real recall_summary.recall_summary_post; "
        "a stub or shim shouldn't have shadowed the import"
    )


def test_web_task_message_route_resolves_runner_run_claude():
    """Pin that neo.web.routes.tasks._runner_module() resolves to a module
    exposing run_claude. The composer POST handler invokes
    _runner_module().run_claude(...) — if a revert drops that call site
    (or renames the symbol), the composer becomes a no-op that silently
    swallows user input. The lazy import is exercised explicitly here so
    the wiring test gate catches the break.

    Ticket: task-chat-detail-view, acceptance #9.
    """
    import importlib

    import neo.web.routes.tasks as tasks_mod
    importlib.reload(tasks_mod)
    runner_mod = tasks_mod._runner_module()
    assert hasattr(runner_mod, "run_claude"), (
        "web composer must reach neo.core.runner.run_claude; if this fails "
        "the /tasks/{n}/message handler will silently no-op user input"
    )


def test_bot_reaction_handler_wired_to_full_review_reactions():
    """Pin the :mag: / :mag_right: reaction → full-review trigger
    wiring. The reaction handler must consult FULL_REVIEW_REACTIONS so
    that a :mag: react on a recall-summary message arms the next reply
    for full-history reload. Reverting the import would silently break
    that override path (acceptance criterion #4)."""
    from neo.channels.slack import bot
    from neo.core import recall_summary
    assert hasattr(bot, "FULL_REVIEW_REACTIONS"), (
        "bot.py must import FULL_REVIEW_REACTIONS; the :mag: trigger has been "
        "silently disabled"
    )
    assert bot.FULL_REVIEW_REACTIONS is recall_summary.FULL_REVIEW_REACTIONS
    # And the canonical reactions must be in the set.
    assert "mag" in bot.FULL_REVIEW_REACTIONS


# ---------------------------------------------------------------------------
# Neutral sentinel + safe-env helpers
# ---------------------------------------------------------------------------
class _NeutralType:
    """A black-hole value safe to return from any stubbed dep. Attribute
    access, calls, indexing, iteration and membership all stay inert so the
    entry point runs to completion regardless of how it consumes a dep's
    return value. Falsy, zero-length, never-equal."""

    def __call__(self, *a, **k):
        return self

    def __getattr__(self, _):
        return self

    def __getitem__(self, _):
        return self

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def __bool__(self):
        return False

    def __contains__(self, _):
        return False

    def __eq__(self, _):
        return False

    def __ne__(self, _):
        return True

    def __hash__(self):
        return 0


_NEUTRAL = _NeutralType()


def _purge_stale_web_modules() -> None:
    """Drop any cached neo.web modules whose __file__ doesn't live under
    this tree's _REPO_ROOT, so the next import resolves against the working
    copy (a stale cached copy hides routes added in this tree and yields a
    confusing ImportError).
    """
    worktree_str = str(_REPO_ROOT)
    for name in list(sys.modules):
        if name != "neo.web" and not name.startswith("neo.web."):
            continue
        mod = sys.modules[name]
        mod_file = getattr(mod, "__file__", "") or ""
        if not mod_file.startswith(worktree_str):
            del sys.modules[name]


def _resolve(path: str):
    """Resolve "pkg.module:attr" to (module_object, attr_name) by its full
    dotted import path -- the canonical neo.* module the entry point uses."""
    if path.startswith("neo.web"):
        _purge_stale_web_modules()
    mod_path, _, attr = path.partition(":")
    return importlib.import_module(mod_path), attr


# Clean (non-neutral) shape for the Read.AI scan so _run_and_post_meeting_followups
# short-circuits cleanly at `if not result["ran"]` without hitting the
# cursor-advance / render branches when the scan itself isn't under test.
_NEUTRAL_SCAN = {
    "ran": False,
    "skipped_reason": "stubbed-by-wiring-test",
    "blocks": [],
    "skipped_no_action": [],
    "new_cursor_ts": None,
}


def _make_safe_env(monkeypatch):
    """Stub every LEAF dependency of the entry points so main() runs the real
    code path with no network / no Claude subprocess / no Gmail / no Slack.

    Deliberately does NOT stub internal wrappers (`_run_and_post_meeting_followups`,
    `_split_and_post_triage`) -- those contain other pinned targets, so
    stubbing them would sever the path we're trying to verify. Their leaf
    deps are stubbed instead.
    """
    triage = importlib.import_module("neo.domain.triage")
    triage_readai = importlib.import_module("neo.domain.app_plugins.readai.followups")
    readai_search = importlib.import_module("neo.domain.app_plugins.readai.client")

    def _stub(mod, name, value):
        # Only stub deps that still exist. If a target was reverted away, we
        # must NOT crash here -- the row's own spy-install + assertion should
        # produce the precise "no longer calls X: PR #N" message instead.
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, value)

    # Waking-hours gate must pass or main() returns before doing anything.
    _stub(triage, "_within_hours", lambda: True)

    # Leaf external deps -> inert neutral.
    _stub(triage, "_count_unread_recent_emails", lambda: _NEUTRAL)
    _stub(triage, "_fetch_calendar_events_next_7_days", lambda: _NEUTRAL)
    _stub(triage, "_post_slack", lambda *a, **k: _NEUTRAL)
    _stub(triage, "run_claude", lambda *a, **k: _NEUTRAL)

    # Read.AI scan -> clean no-op result; Read.AI client -> neutral.
    _stub(triage_readai, "scan_readai_followups", lambda *a, **k: dict(_NEUTRAL_SCAN))
    _stub(triage_readai, "render_followups_message", lambda *a, **k: "")
    _stub(readai_search, "ReadAIClient", lambda *a, **k: _NEUTRAL)


def _run_entry(entry: str) -> None:
    """Invoke the entry-point function exactly as production does (no args).

    Swallows any post-call exception: the spy records the moment the target is
    reached, so a crash *after* that (caused by a neutral stub's return value)
    is irrelevant to whether the wiring exists. A target that is never reached
    leaves `seen` empty regardless -- that's the real signal."""
    mod, fn_name = _resolve(entry)
    fn = getattr(mod, fn_name)
    try:
        fn()
    except Exception:
        pass


def _wiring_id(val):
    return val


@pytest.mark.parametrize("entry,target,why", WIRING, ids=_wiring_id)
def test_entry_invokes_target(entry, target, why, monkeypatch):
    """If this test fails, a previously-shipped wiring has been silently
    reverted. Look at `why` for the original PR, then restore the call."""
    _make_safe_env(monkeypatch)

    seen = []
    entry_mod, _ = _resolve(entry)
    target_mod, attr = _resolve(target)

    def spy(*a, **k):
        seen.append(target)
        return _NEUTRAL

    # Install the spy wherever the symbol is bound: on the target's own module
    # (for `import mod; mod.fn()` call sites) AND on the entry module (for
    # `from mod import fn; fn()` call sites, where the lookup happens in the
    # importer's namespace). Patching both is robust to either import style.
    installed = False
    for m in (entry_mod, target_mod):
        if hasattr(m, attr):
            monkeypatch.setattr(m, attr, spy)
            installed = True
    assert installed, (
        f"wiring target {target} is not bound on its module or on "
        f"{entry.split(':')[0]} — the row is stale (renamed/removed?): {why}"
    )

    _run_entry(entry)

    assert seen, f"{entry} no longer calls {target}: {why}"


def test_every_wiring_row_resolves():
    """Guard the registry itself: a typo'd or stale dotted path must fail
    loudly here rather than silently never-spy in the parametrized test."""
    broken = []
    for entry, target, why in WIRING:
        for label, path in (("entry", entry), ("target", target)):
            try:
                mod, attr = _resolve(path)
            except Exception as e:  # import error
                broken.append(f"{label} {path}: import failed ({e})")
                continue
            if not hasattr(mod, attr):
                broken.append(f"{label} {path}: {attr} missing on {mod.__name__}")
    assert not broken, "stale WIRING rows:\n" + "\n".join(broken)
