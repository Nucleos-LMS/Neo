"""Cross-task agent posts carry the ORIGIN TASK's name, never the requester's.

Two threads can coordinate a hand-off by POSTing into each other via the
composer API with their turn tokens. Without attribution, such a message is
stored under the owner's address and rendered in the app as the OWNER's own
words, so each thread believes the human wrote what the other agent said. So a
turn-token post from a DIFFERENT
task stores ``author = "task:<n>"``, renders as "Task <n>" linking back, and
the receiving brain is told an agent wrote it.

Pinned seams:
  * ``_author_task_number`` / ``_author_display_name`` — parsing + naming;
  * ``_project_message`` — the SPA projection: participant bubble + the
    ``author_task`` link field, never the viewer's own bubble;
  * ``_agent_brain_body`` — the dispatched prompt carries provenance, the
    stored row stays clean;
  * ``thread_context.feed_author`` — model-facing feeds name the task even
    with no resolved display;
  * ``_unattended_agent_chain`` — the ping-pong loop guard's counter;
  * an agent post can never arm a free-text approval (the route skips
    ``try_freetext_approval`` for agent authors — asserted structurally).
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.routes import tasks as tasks_mod  # noqa: E402
from neo.web.routes import api as api_mod  # noqa: E402
from neo.core.thread_context import feed_author  # noqa: E402
from neo.web.org_settings import display_name_for  # noqa: E402


class _Store:
    """Enough store for the naming/projection seams: a task table."""

    def __init__(self, tasks=None, users=None):
        self._tasks = tasks or {}
        self._users = users or {}

    def get_task(self, n):
        return self._tasks.get(int(n))

    def get_user(self, email):
        return self._users.get((email or "").lower())


# --------------------------------------------------------------------------- #
# parsing + naming                                                             #
# --------------------------------------------------------------------------- #

def test_author_task_number_parses_only_real_task_authors():
    f = tasks_mod._author_task_number
    assert f("task:12") == 12
    assert f("TASK:7") == 7
    assert f("avery@org7.example") is None
    assert f("task:") is None
    assert f("task:abc") is None
    assert f("") is None
    assert f(None) is None


def test_display_name_carries_the_origin_tasks_title():
    store = _Store(tasks={12: {"ai_title": "Acme Deep Link"}})
    assert tasks_mod._author_display_name("task:12", store) == (
        "Task 12 — Acme Deep Link"
    )


def test_display_name_survives_a_missing_task_row():
    assert tasks_mod._author_display_name("task:12", _Store()) == "Task 12"
    assert tasks_mod._author_display_name("task:12", None) == "Task 12"


def test_org_settings_display_name_never_capitalizes_a_task_author_as_a_person():
    # The Slack/Teams mirror prefix goes through this helper: "Task 12",
    # never "Task:12" mangled like a mailbox local-part.
    assert display_name_for("task:12") == "Task 12"


def test_feed_author_labels_an_agent_row_without_a_display():
    assert feed_author("task:12") == "Task 12 (agent)"
    # A caller-resolved display (the web path) wins.
    assert feed_author("task:12", display="Task 12 — Acme Deep Link") == (
        "Task 12 — Acme Deep Link"
    )


# --------------------------------------------------------------------------- #
# the SPA projection                                                           #
# --------------------------------------------------------------------------- #

def _agent_row():
    return {
        "id": 1, "kind": "message", "author": "task:12",
        "body": "Coordination from task 12: taking over the scan.",
        "created_at": 1795100275, "task_number": 34,
    }


def test_projection_renders_an_agent_post_as_a_linked_participant():
    store = _Store(tasks={12: {"ai_title": "Acme Deep Link"}})
    out = tasks_mod._project_message(
        _agent_row(), viewer_email="avery@org7.example", store=store)
    # Without attribution this row rendered as the OWNER's own bubble.
    assert out["is_owner"] is False
    assert out["is_participant"] is True
    assert out["author_task"] == 12
    assert out["author_name"] == "Task 12 — Acme Deep Link"


def test_projection_leaves_human_and_echo_rows_unlinked():
    store = _Store()
    human = tasks_mod._project_message(
        {"id": 2, "kind": "message", "author": "avery@org7.example",
         "body": "hi", "task_number": 34},
        viewer_email="avery@org7.example", store=store)
    assert human["author_task"] is None
    assert human["is_owner"] is True
    echo = tasks_mod._project_message(
        {"id": 3, "kind": "message", "author": "echo", "body": "done",
         "task_number": 34},
        viewer_email="avery@org7.example", store=store)
    assert echo["author_task"] is None
    assert echo["is_participant"] is False


# --------------------------------------------------------------------------- #
# the dispatched prompt                                                        #
# --------------------------------------------------------------------------- #

def test_brain_body_carries_provenance_for_agent_posts_only():
    store = _Store(tasks={12: {"ai_title": "Acme Deep Link"}})
    body = "Stop the test sign-in; 12 owns the scan now."
    out = tasks_mod._agent_brain_body("task:12", body, store)
    assert body in out  # the stored words survive verbatim
    assert "Task 12 — Acme Deep Link" in out
    assert "NOT from a human" in out
    assert "post back into task 12" in out
    # A human author passes through untouched.
    assert tasks_mod._agent_brain_body("avery@org7.example", body, store) == body


# --------------------------------------------------------------------------- #
# the loop guard                                                               #
# --------------------------------------------------------------------------- #

def _msg(author, kind="message"):
    return {"kind": kind, "author": author, "body": "x"}


def test_unattended_chain_counts_agent_posts_since_the_last_human():
    rows = [
        _msg("avery@org7.example"),
        _msg("task:12"), _msg("echo"),
        _msg("task:12"), _msg("echo"),
    ]
    assert api_mod._unattended_agent_chain(rows) == 2


def test_unattended_chain_resets_on_a_human_row():
    rows = [_msg("task:12")] * 5 + [_msg("avery@org7.example"), _msg("task:34")]
    assert api_mod._unattended_agent_chain(rows) == 1


def test_unattended_chain_ignores_cards_and_tool_rows():
    rows = [_msg("task:12"), _msg("echo", kind="draft"),
            _msg("echo", kind="tool_call"), _msg("echo")]
    assert api_mod._unattended_agent_chain(rows) == 1
    assert api_mod._unattended_agent_chain([]) == 0
    assert api_mod._unattended_agent_chain(None) == 0


def test_pingpong_cap_is_a_sane_positive_number():
    assert api_mod._AGENT_PINGPONG_CAP >= 1


# --------------------------------------------------------------------------- #
# approvals: an agent post must never arm a card                               #
# --------------------------------------------------------------------------- #

def test_route_source_gates_freetext_approval_on_agent_author():
    """Structural pin: the composer route only reaches try_freetext_approval
    behind ``not agent_author`` — another thread's agent typing "yes send it"
    must not count as the human's tap. (A full app fixture is heavier than
    the guarantee needs; the gate is a one-line condition.)"""
    import inspect

    src = inspect.getsource(api_mod.api_post_message)
    assert "if not saved_paths and not agent_author:" in src
    # And the brain dispatch posts as the task, not the requester:
    assert "author=agent_author or" in src


def test_cold_context_names_the_agent_not_the_owner():
    """The receiving thread's cold prompt renders the agent row under the
    task's name, never under the owner's."""

    class _CtxStore(_Store):
        def __init__(self):
            super().__init__(tasks={12: {"ai_title": "Acme Deep Link"}})
            self._rows = [
                {"kind": "message", "author": "avery@org7.example",
                 "body": "keep going on the orders API"},
                {"kind": "message", "author": "task:12",
                 "body": "Taking over the Acme scan."},
            ]

        def list_vulcan_messages(self, task_number, **kw):
            return list(self._rows)

        def get_thread_summary(self, key):
            return None

        def set_thread_summary(self, *a, **kw):
            pass

    out = tasks_mod._build_context_prompt(_CtxStore(), 34, "status?")
    assert "Task 12 — Acme Deep Link: Taking over the Acme scan." in out
