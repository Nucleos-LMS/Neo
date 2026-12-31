"""Every irreversible outbound surface is behind env_guard.assert_can_send.

WHY THIS FILE EXISTS. ``assert_can_send`` gated on
``VULCAN_ENV == "prod"`` alone, and prod exports ``VULCAN_ENV=prod`` in its
login shell and on every service unit. No conftest overrode it, so
``pytest`` ran the whole suite with the guard returning
silently. It also only covered 5 of 12 outbound modules: a measured run found
the suite reaching graph.microsoft.com 23 times, via
``triage._conversation_id_for`` -> a bare ``GraphClient()._graph_call("POST",
...)`` on the real delegated token, swallowed by a bare ``except Exception``
so it never went red.

These tests IMPORT the modules rather than reading their source text. A
source-text assertion passes vacuously the moment a module moves behind a
stub -- which is exactly how ``test_mail_interface.py`` lost its coverage in
the E2 mail batch.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.core import env_guard  # noqa: E402


# --- the ms_graph transport predicate --------------------------------------
# Drafting must stay OPEN or Neo cannot do its job; transmitting must BLOCK.
# `createReply` makes a draft, `/reply` sends one -- one character of path
# apart, opposite consequences.

@pytest.mark.parametrize("method,path", [
    ("POST", "/me/sendMail"),
    ("POST", "/me/messages/AAA/send"),
    ("POST", "/me/messages/AAA/reply"),
    ("POST", "/me/messages/AAA/replyAll"),
    ("POST", "/me/messages/AAA/forward"),
    ("DELETE", "/me/messages/AAA"),
])
def test_transmitting_graph_paths_are_irreversible(method, path):
    from neo.domain import ms_graph
    assert ms_graph._is_irreversible(method, path) is True


@pytest.mark.parametrize("method,path", [
    ("GET", "/me/messages"),
    ("POST", "/me/messages"),                      # create a draft
    ("PATCH", "/me/messages/AAA"),                 # edit a draft
    ("POST", "/me/messages/AAA/attachments"),
    ("POST", "/me/messages/AAA/createReply"),      # NOT /reply
    ("POST", "/me/messages/AAA/createReplyAll"),
    ("POST", "/me/messages/AAA/createForward"),
    ("POST", "/me/translateExchangeIds"),
])
def test_drafting_graph_paths_stay_open(method, path):
    from neo.domain import ms_graph
    assert ms_graph._is_irreversible(method, path) is False


def test_graph_transport_blocks_a_send_under_pytest():
    """The transport gate fires before any network work happens."""
    from neo.domain import ms_graph
    c = ms_graph.GraphClient.__new__(ms_graph.GraphClient)  # no creds needed
    with pytest.raises(RuntimeError, match="under pytest"):
        c._graph_call("POST", "/me/sendMail", json_body={})


# --- every named send surface ----------------------------------------------

def _calls_guard(fn, *args, **kwargs) -> bool:
    """True if calling fn trips the under-pytest guard before doing anything."""
    try:
        fn(*args, **kwargs)
    except RuntimeError as e:
        return "under pytest" in str(e)
    except Exception:
        return False
    return False


def test_every_outbound_module_imports_the_guard():
    """A module with an irreversible surface must bind assert_can_send.

    Import-based, not source-text-based: this still holds if the module moves
    behind a stub.
    """
    missing = []
    import importlib
    for name in ("neo.domain.ms_graph", "neo.domain.mail_adapters",
                 "neo.domain.email_app", "neo.domain.buffer",
                 "neo.domain.app_plugins.easypost.client", "neo.domain.youtube",
                 "neo.domain.imessages", "neo.domain.draft_send",
                 "neo.channels.slack.slack_api"):
        mod = importlib.import_module(name)
        if not hasattr(mod, "assert_can_send"):
            missing.append(name)
    assert not missing, f"outbound modules not bound to the guard: {missing}"


def test_imessage_queue_is_guarded_at_the_insert():
    """An outbox row IS the send -- the Mac drains the table and delivers."""
    from neo.domain import imessages
    assert _calls_guard(
        imessages.queue_outbound, body="hi", handle="+15555550123"
    )


def test_gmail_adapter_send_draft_is_guarded():
    """googleapiclient rides httplib2, so no urlopen-level guard can see it."""
    from neo.domain import mail_adapters
    acct = mail_adapters.GmailMail.__new__(mail_adapters.GmailMail)
    assert _calls_guard(acct.send_draft, "draft-1")


def test_graph_adapter_send_draft_is_guarded():
    from neo.domain import mail_adapters
    acct = mail_adapters.MicrosoftGraphMail.__new__(
        mail_adapters.MicrosoftGraphMail
    )
    assert _calls_guard(acct.send_draft, "draft-1")


def test_buffer_publish_is_guarded():
    """Buffer publish goes LIVE to real social channels."""
    from neo.domain import buffer
    c = buffer.BufferClient.__new__(buffer.BufferClient)
    assert _calls_guard(c.publish, "hello world")


def test_easypost_buy_is_guarded():
    """buy_shipment spends real money."""
    from neo.domain.app_plugins.easypost import client as easypost
    c = easypost.EasypostClient.__new__(easypost.EasypostClient)
    assert _calls_guard(c.buy_shipment, "shp_1", "rate_1")


def test_youtube_upload_is_guarded():
    """upload_video publishes a real public video."""
    from neo.domain import youtube
    c = youtube.YouTubeClient.__new__(youtube.YouTubeClient)
    assert _calls_guard(c.upload_video, "/nonexistent.mp4", "title")


def test_email_app_send_mail_is_guarded():
    """The app-only client can really send mail, so it must be guarded."""
    from neo.domain import email_app
    c = email_app.AppOnlyGraphClient.__new__(email_app.AppOnlyGraphClient)
    assert _calls_guard(
        c.send_mail, to=["a@b.c"], subject="s", body_html="<p>x</p>"
    )


# --- the interlock is what makes all of the above true ----------------------

def test_the_suite_is_never_told_it_is_production():
    """conftest pins VULCAN_ENV; the interlock means it would not matter."""
    import os
    assert os.environ.get("VULCAN_ENV") != "prod"
    assert env_guard.under_test() is True


# --- the deny list cannot silently rot -------------------------------------
#
# A deny list has the same failure mode as the method list it replaced: it is
# correct on the day it is written and wrong the first time someone adds a
# call site. It already happened once -- the list shipped covering only the
# mail verbs, and an AST audit found `/invitations`, `/invite` and
# `/me/events` reaching real people straight through it.
#
# So the list is no longer trusted to be complete: this test re-derives every
# non-GET `_graph_call` in the module and fails on any path that has not been
# explicitly classified. Adding an ungated mutating call is now a red suite,
# not a silent hole.

#: Non-GET Graph paths deliberately left OPEN, each with the reason. These are
#: reversible or local: a draft can be deleted, a file upload is not a send.
_REVIEWED_OPEN = {
    "/me/messages": "creates a DRAFT; the drafting half must keep working",
    "/me/messages/{x}": "PATCHes a draft",
    "/me/messages/{x}/{x}": "createReply/createReplyAll/createForward -> draft",
    "/me/messages/{x}/attachments": "stages an attachment onto a draft",
    "/me/findMeetingTimes": "read-shaped POST; proposes slots, mails nobody",
    "{x}/contacts": "writes a contact into the mailbox; reaches no one",
    "/teams/{x}/members": "membership change, not a transmission",
    "/chats": "resolves the oneOnOne chat; send_teams_chat carries its OWN "
              "named guard because /chats/{id}/messages cannot be told from "
              "a draft BY PATH",
    "/chats/{x}/messages": "covered by send_teams_chat's named guard",
    "/drives/{x}/items/{x}/content": "file bytes to SharePoint; not a send",
    "/drives/{x}/{x}:/{x}:/content{x}": "the same from a turn, where the service "
        "holds the key and asks unless the folder is the person's own and unshared",
}

#: Mutating call sites whose PATH is a local variable, so the AST cannot read
#: it and the audit above is blind to them. Pinned by name so that adding a
#: fifth is also a red suite rather than a silent gap in the audit's own
#: coverage. All four write files or soft-delete a message Neo itself posted;
#: none of them mail a human.
_DYNAMIC_PATH_SITES = {
    "create_folder",
    "upload_file",
    "upload_large_file",
    "soft_delete_channel_message",
}


def _ms_graph_source() -> str:
    """The source text of the ms_graph module the suite actually imports.

    Deliberately NOT a hardcoded path. A path can point at a 10-line
    re-export stub after a module move, and ``ast.parse`` on a stub finds
    zero ``_graph_call`` sites
    -- so both audits below would have gone GREEN while auditing nothing. A
    vacuous pass is worse than a red: it is the guard's own coverage test
    reporting success over an empty file. Reading ``__file__`` off the
    imported module follows the move wherever it lands next.
    """
    from neo.domain import ms_graph
    return Path(ms_graph.__file__).read_text()


def _graph_call_sites():
    """Every non-GET `_graph_call` in ms_graph.py, as (lineno, method, path).

    Literal f-string interpolations collapse to `{x}` so the shape is stable
    across renames of the local variable holding an id.
    """
    import ast

    src = _ms_graph_source()
    tree = ast.parse(src)

    def literal(node):
        if isinstance(node, ast.Constant):
            return str(node.value)
        if isinstance(node, ast.JoinedStr):
            out = ""
            for v in node.values:
                out += v.value if isinstance(v, ast.Constant) else "{x}"
            return out
        return None

    sites = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_graph_call"
            and node.args
        ):
            continue
        method = literal(node.args[0])
        path = literal(node.args[1]) if len(node.args) > 1 else None
        if method is None or path is None:
            continue
        if method.upper() == "GET":
            continue
        sites.append((node.lineno, method.upper(), path))
    return sites


def test_the_audit_can_actually_see_the_call_sites():
    """Guards the guard: an AST walk that silently matches nothing would make
    every assertion below pass vacuously -- the same bug as a source-text
    test. ms_graph has ~27 mutating call sites; a handful means the walk
    broke."""
    sites = _graph_call_sites()
    assert len(sites) >= 20, f"AST walk found only {len(sites)} call sites"


def test_every_mutating_graph_path_is_classified():
    """Any non-GET Graph call is either gated or on the reviewed-open list.

    If this fails you added a mutating call site. Decide which it is:
    does the round-trip reach a HUMAN (mail, invite, calendar attendee) or
    destroy data? Then it belongs behind the guard -- add its path to
    ``_IRREVERSIBLE_PATH_RE``. Otherwise add it to ``_REVIEWED_OPEN`` with
    the reason it is safe.
    """
    from neo.domain import ms_graph
    unclassified = []
    for lineno, method, path in _graph_call_sites():
        if ms_graph._is_irreversible(method, path):
            continue
        if path in _REVIEWED_OPEN:
            continue
        unclassified.append(f"  ms_graph.py:{lineno}  {method} {path}")

    assert not unclassified, (
        "ungated, unclassified mutating Graph call(s):\n"
        + "\n".join(unclassified)
        + "\n\nGate it in _IRREVERSIBLE_PATH_RE, or justify it in "
        "_REVIEWED_OPEN."
    )


def test_reviewed_open_list_has_no_dead_entries():
    """A reviewed-open entry for a call site that no longer exists is stale
    permission -- it would silently bless a future path that happens to reuse
    the string."""
    live = {path for _, _, path in _graph_call_sites()}
    from neo.domain import ms_graph
    dead = [
        p
        for p in _REVIEWED_OPEN
        if p not in live and not ms_graph._is_irreversible("POST", p)
    ]
    assert not dead, f"_REVIEWED_OPEN entries with no call site: {dead}"


def test_calendar_reads_are_not_blocked_by_the_event_rule():
    """`/me/events` is gated for POST/PATCH because it mails attendees -- but
    it is also how the calendar is READ. Matching on path alone would have
    taken list_calendar_events, and all scheduling, down with it."""
    from neo.domain import ms_graph
    assert not ms_graph._is_irreversible("GET", "/me/events")
    assert not ms_graph._is_irreversible("GET", "/me/events/evt-1")
    assert not ms_graph._is_irreversible("GET", "/users/someone@x.com")
    assert ms_graph._is_irreversible("POST", "/me/events")
    assert ms_graph._is_irreversible("PATCH", "/me/events/evt-1")


def test_the_four_paths_the_audit_caught_are_gated():
    """Regression pins for the exact shapes that were sailing through."""
    from neo.domain import ms_graph
    assert ms_graph._is_irreversible("POST", "/invitations")
    assert ms_graph._is_irreversible(
        "POST", "/drives/d/items/i/invite"
    )
    assert ms_graph._is_irreversible("POST", "/me/events")
    assert ms_graph._is_irreversible("POST", "/users")
    assert ms_graph._is_irreversible("PATCH", "/users/u-1")


def test_dynamic_path_call_sites_are_pinned():
    """The AST audit is blind to a `_graph_call` whose path is a variable.

    That blindness is the audit's own weak point, so the blind spots are
    enumerated: if someone adds a mutating call with a computed path, this
    fails and forces the same classify-it decision instead of quietly
    widening the gap.
    """
    import ast

    src = _ms_graph_source()
    tree = ast.parse(src)
    funcs = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for ln in range(fn.lineno, (fn.end_lineno or fn.lineno) + 1):
                funcs[ln] = fn.name

    dynamic = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_graph_call"
            and len(node.args) > 1
        ):
            continue
        verb = node.args[0]
        if not (isinstance(verb, ast.Constant) and str(verb.value).upper() != "GET"):
            continue
        if not isinstance(node.args[1], (ast.Constant, ast.JoinedStr)):
            dynamic.add(funcs.get(node.lineno, f"line-{node.lineno}"))

    assert dynamic == _DYNAMIC_PATH_SITES, (
        f"dynamic-path mutating call sites changed: "
        f"added={sorted(dynamic - _DYNAMIC_PATH_SITES)} "
        f"removed={sorted(_DYNAMIC_PATH_SITES - dynamic)}"
    )
