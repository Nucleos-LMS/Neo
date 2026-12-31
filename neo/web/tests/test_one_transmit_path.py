"""G4 — ONE TRANSMIT PATH: the choke point and the promotion lint that
makes it stick.

Neo's ~24 decision paths grew their own wires out — graph.reply in the
email channel, fast_brain speaking through a raw messages.create, an
autonomous Twilio callback, triage posting Slack on its own token. G1 proved
the fix's shape for email cards (the HOST verifies the human who armed a
send); G4 generalizes it: ``neo.core.transmit.transmit()`` is the one door,
it fails CLOSED, and a promotion gate freezes today's direct-transmit call
sites in ``tools/transmit_allowlist.txt`` so the set can only shrink.

Invariants proven here:
1. ARMED → the injected sender runs, exactly once, and its result returns.
2. UNARMED → a typed ``TransmitRefused``, and the sender is NEVER called.
3. The lint sees a synthetic new direct send and refuses with the fix in
   the message; the current tree passes against the shipped allowlist; a
   grown (or deleted) allowlist is refused.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

# Paths are relative to THIS file — the promotion gate runs suites in a
# detached worktree, and a hardcoded install path would import the DEPLOYED
# code instead of the candidate's.
_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import neo_promote as ep  # noqa: E402
from neo.core import transmit as tx  # noqa: E402


# --------------------------------------------------------------------------
# 1. The choke point itself
# --------------------------------------------------------------------------

class _Sender:
    def __init__(self, result="sent-ok"):
        self.calls = 0
        self.result = result

    def __call__(self):
        self.calls += 1
        return self.result


def test_armed_transmit_calls_the_sender_once_and_returns_its_result():
    sender = _Sender()
    out = tx.transmit(
        channel="email", armed_by="alex@example.com", send=sender,
        recipients=["member_f@example.net"], payload_ref="draft-1", task_number=7,
    )
    assert out == "sent-ok"
    assert sender.calls == 1


@pytest.mark.parametrize("who", [None, "", "   ", "echo", "vulcan",
                                 "selfdrive-auto", "system", "auto",
                                 "reminder", "email", "not-an-email"])
def test_unarmed_transmit_is_a_typed_refusal_and_nothing_sends(who):
    sender = _Sender()
    with pytest.raises(tx.TransmitRefused) as exc:
        tx.transmit(channel="slack", armed_by=who, send=sender,
                    payload_ref="draft-9")
    assert sender.calls == 0, "a refused transmit must never touch the wire"
    # Typed AND self-describing: the caller can tell policy from plumbing.
    assert exc.value.channel == "slack"
    assert exc.value.payload_ref == "draft-9"
    assert isinstance(exc.value, RuntimeError)


def test_armed_identity_is_normalized_like_g1():
    assert tx.host_armed_identity(" Alex@Example.com ") == "alex@example.com"
    assert tx.host_armed_identity("echo") is None
    assert tx.host_armed_identity(None) is None


def test_provider_failures_propagate_unchanged():
    """The gate arms; it does not absorb wire errors into soft success."""
    def boom():
        raise ConnectionError("smtp fell over")
    with pytest.raises(ConnectionError):
        tx.transmit(channel="email", armed_by="alex@example.com", send=boom)


def test_g1_arming_rule_and_g4_share_one_implementation():
    """neo/web/routes/tasks.py delegates its G1 check here — one rule, one
    machine-author list, no drift between the card path and the choke."""
    pytest.importorskip("authlib")
    pytest.importorskip("fastapi")
    from neo.web.routes import tasks as tasks_mod
    assert tasks_mod._MACHINE_AUTHORS == tx.MACHINE_AUTHORS
    for who in (None, "echo", "selfdrive-auto", "not-an-email"):
        assert tasks_mod._host_armed_identity(who) is None
    assert tasks_mod._host_armed_identity("Alex@Example.com ") == "alex@example.com"


# --------------------------------------------------------------------------
# 2. The scanner — pure functions over (path, text)
# --------------------------------------------------------------------------

def test_scanner_sees_a_direct_send_and_skips_tests_mocks_and_comments():
    files = [
        ("neo/domain/rogue.py",
         "import requests\n"
         "# chat.postMessage mentioned in a comment does not count\n"
         'requests.post("https://slack.com/api/chat.postMessage", data=x)\n'),
        ("neo/tests/test_rogue.py", "client.chat_postMessage(x=1)\n"),
        ("neo/web/tests/fake_graph.py", 'graph.post("/me/sendMail")\n'),
        ("neo/domain/test_mockish.py", "svc.users().messages().send()\n"),
        ("neo/core/transmit.py", 'POST "/me/sendMail"\n'),  # the choke itself
        ("docs/notes.txt", "chat_postMessage everywhere\n"),  # not .py
    ]
    sites = ep.transmit_sites_in(files)
    assert sites == {("neo/domain/rogue.py", "slack_post"): [3]}


def test_scanner_classifies_every_offender_family():
    text = "\n".join([
        'graph._graph_call("POST", "/me/sendMail", ...)',
        "graph.reply_all_to_message(mid, body_html=h)",
        "client.chat_postMessage(channel=c, text=t)",
        'svc.users().drafts().send(userId="me", body=b)',
        "cli.messages.create(model=m, messages=msgs)",
        'url = f"https://api.twilio.com/.../Calls.json"',
        '"https://api.elevenlabs.io/v1/convai/twilio/outbound-call"',
        "import smtplib",
    ])
    sites = ep.transmit_sites_in([("neo/domain/kitchen_sink.py", text)])
    names = {n for (_, n) in sites}
    assert names == {"graph_sendmail", "graph_reply", "slack_post",
                     "gmail_send", "messages_create", "twilio_dial",
                     "elevenlabs_dial", "smtp"}


def test_allowlist_parser_ignores_comments_and_junk():
    parsed = ep.parse_transmit_allowlist(
        "# header\n"
        "\n"
        "neo/domain/triage.py :: slack_post :: 2\n"
        "malformed line without separators\n"
        "a.py :: b :: not-a-number\n"
    )
    assert parsed == {("neo/domain/triage.py", "slack_post"): 2}


def _tree_py_files():
    """The candidate tree's tracked .py files, read from disk.

    git ls-files keeps untracked scratch (a dev box's _probe.py) from
    failing the suite; if git is unavailable, fall back to walking."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--", "*.py"], cwd=str(_REPO_ROOT),
            capture_output=True, text=True, timeout=60)
        names = [l for l in out.stdout.splitlines() if l.strip()]
    except OSError:
        names = []
    if not names:
        names = []
        skip = {".git", ".venv", "node_modules", "__pycache__", "recordings",
                "dist", "workspaces"}
        for root, dirs, fns in os.walk(_REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in skip]
            for fn in fns:
                if fn.endswith(".py"):
                    p = Path(root, fn)
                    names.append(str(p.relative_to(_REPO_ROOT)))
    for name in names:
        p = _REPO_ROOT / name
        try:
            yield name, p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue


def test_current_tree_has_no_transmit_outside_the_allowlist():
    """The tree this test ships in passes its own gate — every direct
    transmit is frozen in tools/transmit_allowlist.txt, and the scan still
    SEES the known offenders (an empty scan would mean the lint went blind,
    not that the tree got clean)."""
    allow = ep.parse_transmit_allowlist(
        (_REPO_ROOT / ep.TRANSMIT_ALLOWLIST_FILE).read_text())
    assert allow, "the frozen allowlist must ship with the tree"
    sites = ep.transmit_sites_in(_tree_py_files())
    over = {
        k: (len(v), allow.get(k, 0)) for k, v in sites.items()
        if len(v) > allow.get(k, 0)
    }
    assert not over, (
        f"direct transmits outside the frozen allowlist: {over} — route them "
        "through neo.core.transmit.transmit()")
    # The audit's named offenders are still visible to the scan:
    for key in [("neo/channels/email_channel.py", "graph_reply"),
                ("neo/domain/triage.py", "slack_post"),
                ("neo/channels/share_handler.py", "slack_post")]:
        assert key in sites, f"scanner no longer sees known offender {key}"


def test_slack_main_reply_path_is_inside_the_gate():
    """D2/S2 — close the hole the scan could not see.

    Neo's answer on Slack left through Bolt's injected ``say``, which lives
    in the installed ``slack_bolt`` package — outside this repo, so outside
    this scan's file walk. bot.py's SEVEN allowlisted raw-post sites were the
    peripheral ones (reaper, pollers, approval notice); the main reply path
    was neither on the choke point nor on the allowlist. It was simply not
    counted. Now every Slack send in bot.py goes through
    ``neo.domain.app_plugins.slack.transmit`` → ``slack_api.post_message``, and this asserts
    the hole stays shut: no allowlist row, no raw post, no bare ``say(`` call.
    """
    import ast

    allow = ep.parse_transmit_allowlist(
        (_REPO_ROOT / ep.TRANSMIT_ALLOWLIST_FILE).read_text())
    assert ("neo/channels/slack/bot.py", "slack_post") not in set(allow), (
        "the allowlist only shrinks: bot.py's row was migrated onto "
        "the Slack door and must not come back"
    )
    bot_src = (_REPO_ROOT / "neo/channels/slack/bot.py").read_text(encoding="utf-8")
    sites = ep.transmit_sites_in(iter([("neo/channels/slack/bot.py", bot_src)]))
    assert not sites, f"bot.py transmits directly again: {sites}"
    says = [
        n.lineno for n in ast.walk(ast.parse(bot_src))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "say"
    ]
    assert not says, (
        f"bot.py calls Bolt's `say` at lines {says} — a send this scan cannot "
        "see. Route it through neo.domain.app_plugins.slack.transmit."
    )


# --------------------------------------------------------------------------
# 3. The gate — refusal shapes, with git faked out
# --------------------------------------------------------------------------

_SHA, _DEPLOY = "c" * 40, "d" * 40


def _fake_git(monkeypatch, show_map, grep_map, moves=()):
    """``moves`` = (status, old, new) triples, as ``git diff --name-status``
    prints them for a rename (``R100``) or a copy (``C099``)."""
    diff_out = "\n".join(f"{st}\t{old}\t{new}" for st, old, new in moves)

    def fake(*args, cwd=None, check=True):
        if args[0] == "show":
            return show_map.get(args[1], "")
        if args[0] == "grep":
            commit = args[-3]  # [...needles..., commit, "--", "*.py"]
            return grep_map.get(commit, "")
        if args[0] == "diff":
            return diff_out
        raise AssertionError(f"unexpected git call: {args}")
    monkeypatch.setattr(ep, "_git", fake)


def _grep_rows(commit, *sites):
    return "\n".join(f"{commit}:{path}:{line}:{content}"
                     for path, line, content in sites)


def test_gate_refuses_a_new_direct_send_with_the_fix_in_the_message(monkeypatch):
    allow = "neo/domain/triage.py :: slack_post :: 1\n"
    _fake_git(
        monkeypatch,
        {f"{_SHA}:{ep.TRANSMIT_ALLOWLIST_FILE}": allow,
         f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}": allow},
        {_SHA: _grep_rows(
            _SHA,
            ("neo/domain/triage.py", 10, "slack.chat_postMessage(channel=c)"),
            ("neo/domain/new_feature.py", 44,
             "client.chat_postMessage(channel=dm, text=t)"),
        )},
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    msg = str(exc.value)
    assert "neo/domain/new_feature.py" in msg
    assert "neo/core/transmit" in msg  # the fix, in the refusal


def test_gate_passes_when_every_site_is_frozen(monkeypatch):
    allow = "neo/domain/triage.py :: slack_post :: 2\n"
    _fake_git(
        monkeypatch,
        {f"{_SHA}:{ep.TRANSMIT_ALLOWLIST_FILE}": allow,
         f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}": allow},
        {_SHA: _grep_rows(
            _SHA,
            ("neo/domain/triage.py", 10, "slack.chat_postMessage(channel=c)"),
            ("neo/domain/triage.py", 90, "slack.chat_postMessage(channel=c)"),
            ("neo/tests/test_triage.py", 5,
             "fake.chat_postMessage(channel=c)"),  # tests stay exempt
        )},
    )
    ep._check_one_transmit_path(_DEPLOY, _SHA)  # no raise


def test_gate_refuses_allowlist_growth_vs_deploy_baseline(monkeypatch):
    _fake_git(
        monkeypatch,
        {f"{_SHA}:{ep.TRANSMIT_ALLOWLIST_FILE}":
            "neo/domain/triage.py :: slack_post :: 1\n"
            "neo/domain/new_feature.py :: slack_post :: 1\n",
         f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}":
            "neo/domain/triage.py :: slack_post :: 1\n"},
        {_SHA: ""},
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "GREW" in str(exc.value)
    assert "only shrink" in str(exc.value)


def test_gate_allows_the_allowlist_to_shrink(monkeypatch):
    _fake_git(
        monkeypatch,
        {f"{_SHA}:{ep.TRANSMIT_ALLOWLIST_FILE}":
            "neo/domain/triage.py :: slack_post :: 1\n",
         f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}":
            "neo/domain/triage.py :: slack_post :: 1\n"
            "neo/domain/migrated.py :: slack_post :: 1\n"},
        {_SHA: _grep_rows(
            _SHA,
            ("neo/domain/triage.py", 10, "slack.chat_postMessage(channel=c)"),
        )},
    )
    ep._check_one_transmit_path(_DEPLOY, _SHA)  # no raise


def test_gate_refuses_deleting_the_allowlist_once_deployed(monkeypatch):
    _fake_git(
        monkeypatch,
        {f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}":
            "neo/domain/triage.py :: slack_post :: 1\n"},
        {_SHA: ""},
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert ep.TRANSMIT_ALLOWLIST_FILE in str(exc.value)


def test_gate_is_silent_on_a_pre_g4_pair(monkeypatch):
    """Neither side has the allowlist yet: nothing to measure, no refusal
    (the bootstrap promotion itself must not be blocked by its own gate)."""
    _fake_git(monkeypatch, {}, {_SHA: ""})
    ep._check_one_transmit_path(_DEPLOY, _SHA)  # no raise


# --------------------------------------------------------------------------
# 4. A row FOLLOWS ITS FILE through a move
#
# The allowlist is keyed on PATH, which froze every listed call site in
# place: keep the row at the old path and the scan reports unlisted
# transmits at the new one; repath the row and it reads as growth. Both
# refuse, which is why slack_api.py could not move in B7 and why four B10
# channel modules and four B11 voice modules were queued behind it.
#
# The move an E2 batch makes is a COPY in git's eyes, not a rename: the body
# lands at neo/domain/x.py and an import stub stays at the old path until
# E3. So these fixtures say C099, the shape the real batches produce.
# --------------------------------------------------------------------------

_MOVE = ("C099", "old/slack_api.py", "neo/domain/slack_api.py")


def _moved_fixture(monkeypatch, cand_allow, sites, moves=(_MOVE,),
                   deploy_allow="old/slack_api.py :: slack_post :: 2\n"):
    _fake_git(
        monkeypatch,
        {f"{_SHA}:{ep.TRANSMIT_ALLOWLIST_FILE}": cand_allow,
         f"{_DEPLOY}:{ep.TRANSMIT_ALLOWLIST_FILE}": deploy_allow},
        {_SHA: _grep_rows(_SHA, *sites)},
        moves=moves,
    )


_POST = "client.chat_postMessage(channel=c, text=t)"


def test_a_moved_file_carries_its_allowlist_row_to_the_new_path(monkeypatch):
    """(a) The unblock. The row is repathed in the SAME commit that moves the
    file, the count is unchanged, and the gate passes: the two transmit sites
    that were frozen at old/slack_api.py are the same two sites, now at
    neo/domain/slack_api.py. The stub left behind transmits nothing."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST)],
    )
    ep._check_one_transmit_path(_DEPLOY, _SHA)  # no raise


def test_a_move_that_adds_a_transmit_site_still_refuses(monkeypatch):
    """(b) Following a rename must not become a laundry chute. A third send
    appears in the moved file; the repathed row is bumped to cover it. The
    vacated row funds 2, not 3, so the extra one refuses."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 3\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("neo/domain/slack_api.py", 91, _POST)],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    msg = str(exc.value)
    assert "GREW" in msg
    assert "neo/domain/slack_api.py" in msg
    assert "freed 1 too few" in msg  # names what the move could not fund


def test_a_move_that_adds_a_site_without_bumping_the_row_refuses(monkeypatch):
    """(b, the other half) Same extra send, row left at 2 to dodge the growth
    check. The site scan catches it at the new path."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("neo/domain/slack_api.py", 91, _POST)],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "3 site(s)" in str(exc.value)
    assert "permits 2" in str(exc.value)


def test_a_brand_new_file_with_a_transmit_site_still_refuses(monkeypatch):
    """(c) A move elsewhere in the same candidate grants nothing to an
    unrelated new file. Both the unlisted-site path and the grown-row path
    refuse."""
    _moved_fixture(  # row not listed -> the site scan refuses
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("neo/domain/new_feature.py", 12, _POST)],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "neo/domain/new_feature.py" in str(exc.value)

    _moved_fixture(  # ...and listing it is growth with no move under it
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n"
        "neo/domain/new_feature.py :: slack_post :: 1\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("neo/domain/new_feature.py", 12, _POST)],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "GREW" in str(exc.value)
    assert "neo/domain/new_feature.py" in str(exc.value)


def test_a_repathed_row_with_no_move_under_it_refuses(monkeypatch):
    """(d) The credit comes from git's own rename/copy detection, not from
    the author's say-so. Same repathed row, no move in the diff: refused."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST)],
        moves=(),            # git saw no rename and no copy
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "GREW" in str(exc.value)
    assert "moved from" not in str(exc.value)


def test_a_copy_that_keeps_transmitting_at_both_paths_cannot_double(monkeypatch):
    """The hole a naive implicit-follow leaves. A COPY leaves the source
    alive; keep its row AND claim the same allowance at the new path and the
    tree now has four frozen sends where two were frozen. The budget is what
    the old row VACATED, so a row that vacated nothing funds nothing."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n"
        "old/slack_api.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("old/slack_api.py", 31, _POST),
         ("old/slack_api.py", 77, _POST)],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "GREW" in str(exc.value)
    assert "neo/domain/slack_api.py" in str(exc.value)


def test_one_vacated_row_funds_only_one_destination(monkeypatch):
    """Copied to TWO new paths with the source row deleted. One move is
    funded; the second has nothing left to spend and refuses. The pool is
    consumed in sorted order, so which one refuses is deterministic."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 2\n"
        "neo/domain/slack_api2.py :: slack_post :: 2\n",
        [("neo/domain/slack_api.py", 31, _POST),
         ("neo/domain/slack_api.py", 77, _POST),
         ("neo/domain/slack_api2.py", 31, _POST),
         ("neo/domain/slack_api2.py", 77, _POST)],
        moves=(_MOVE,
               ("C099", "old/slack_api.py", "neo/domain/slack_api2.py")),
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    msg = str(exc.value)
    assert "neo/domain/slack_api2.py" in msg
    assert "neo/domain/slack_api.py ::" not in msg  # the first one WAS funded


def test_credit_is_per_pattern_so_a_move_cannot_change_what_it_sends(monkeypatch):
    """Fail closed on the ambiguous case: the file moves and its send changes
    KIND (a Slack post becomes a Graph sendMail). A vacated slack_post row
    funds slack_post and nothing else, so the new pattern refuses."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: graph_sendmail :: 2\n",
        [("neo/domain/slack_api.py", 31, "graph.sendMail(body)"),
         ("neo/domain/slack_api.py", 77, "graph.sendMail(body)")],
    )
    with pytest.raises(ep.PromotionRefused) as exc:
        ep._check_one_transmit_path(_DEPLOY, _SHA)
    assert "GREW" in str(exc.value)
    assert "graph_sendmail" in str(exc.value)


def test_a_move_may_also_shrink_its_row(monkeypatch):
    """Migrating a call site onto the choke point WHILE moving the file is
    still a shrink, not growth: two frozen sites become one."""
    _moved_fixture(
        monkeypatch,
        "neo/domain/slack_api.py :: slack_post :: 1\n",
        [("neo/domain/slack_api.py", 31, _POST)],
    )
    ep._check_one_transmit_path(_DEPLOY, _SHA)  # no raise


def test_real_e2_move_commits_register_as_copies(monkeypatch):
    """The mechanic rests on git scoring a stub-behind move as a COPY, and on
    _moved_sources ASKING git for copies. Both halves are load-bearing and
    neither is visible to the fixtures above, which stub out ``_git``.

    So drive the real function over a real batch commit in THIS repo: B9
    moved org_apps.py and left an import stub, which git scores C100, not
    R100. Drop the ``-C`` and this is the test that notices — otherwise the
    gate would quietly refuse every E2 move again, the exact B7 wall this
    change exists to remove.
    """
    sha = subprocess.run(
        ["git", "log", "--format=%H", "-1", "--grep=E2 Batch 9"],
        cwd=str(_REPO_ROOT), capture_output=True, text=True,
        timeout=60).stdout.strip()
    if not sha:
        pytest.skip("B9 move commit not in this worktree's history")

    # _git resolves its cwd from ep.REPO, which defaults to the DEPLOYED
    # tree; point it at the worktree these tests live in.
    monkeypatch.setattr(ep, "REPO", _REPO_ROOT)
    moved = ep._moved_sources(f"{sha}^", sha)

    assert "neo/domain/org_apps.py" in moved, (
        "_moved_sources no longer pairs a stub-behind module move, so the "
        "gate's rename-follow would refuse every E2 batch. Either git "
        f"changed or copy detection was dropped. Saw: {sorted(moved)[:5]}")
    assert any(src != "neo/domain/org_apps.py" and src.endswith("/org_apps.py")
               for src in moved["neo/domain/org_apps.py"]), moved["neo/domain/org_apps.py"]


def test_moved_sources_survives_a_git_failure_by_granting_nothing(monkeypatch):
    """Fail CLOSED. If git errors (or its rename limit skips detection) the
    result is no pairs, which funds no repathed row, which refuses exactly
    as the gate did before this change — never an open door."""
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "")
    assert ep._moved_sources(_DEPLOY, _SHA) == {}

    # ...and a garbled line is skipped rather than guessed at.
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "R100\tonly-two-fields\n")
    assert ep._moved_sources(_DEPLOY, _SHA) == {}
