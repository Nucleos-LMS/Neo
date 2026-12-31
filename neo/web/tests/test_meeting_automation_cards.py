"""Cards emitted by a MEETING automation turn must become cards, not JSON.

Regression for a meeting thread: the
Read.AI meeting automation appended the model's reply to the thread verbatim.
The web turn path parses card markers; this one never did. So the POST-stage
recap arrived with a literal

    [CONNECT_CARD: {"slug":"readai","mode":"reconnect", ...}]

sitting in the prose — the reader saw the same card rendered properly earlier in the
thread and then repeated below as raw JSON, with no button on it. Read.AI was
disconnected at the time, so the one affordance that would have fixed it
was the thing that failed to render.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import claude_tools  # noqa: E402
from neo.web import automations  # noqa: E402


class _Store:
    """Records append_vulcan_message calls the way the real store persists."""

    def __init__(self, fail: bool = False) -> None:
        self.rows: list[dict] = []
        self.fail = fail

    def append_vulcan_message(self, **kw):
        if self.fail:
            raise RuntimeError("store is down")
        self.rows.append(kw)
        return len(self.rows)

    def get_vulcan_draft(self, task_number, draft_id):
        return None         # no card with this id yet


REPLY = (
    "Read.AI's grant is dead, so no transcript exists.\n\n"
    '[CONNECT_CARD: {"slug":"readai","mode":"reconnect","reason":"invalid_grant"}]'
)


def test_connect_marker_becomes_a_card_row_and_leaves_the_prose():
    store = _Store()
    out = claude_tools.persist_cards(store, 2872, REPLY, source="readai", now=99)

    assert "CONNECT_CARD" not in out
    assert "Read.AI's grant is dead" in out

    assert len(store.rows) == 1
    row = store.rows[0]
    assert row["kind"] == "connect"
    assert row["source"] == "readai"
    assert row["task_number"] == 2872
    assert row["draft_id"] == "connect-readai"
    meta = json.loads(row["draft_meta_json"])
    assert meta["slug"] == "readai"
    assert meta["mode"] == "reconnect"
    # Labelled well enough to render without a live request context.
    assert meta["display_name"]
    assert meta["start_route"]


def test_every_card_kind_is_persisted():
    store = _Store()
    text = (
        'a\n[DRAFT_CARD: {"type":"email","draft_id":"d1","body":"hi"}]\n'
        'b\n[CONNECT_CARD: {"slug":"clickup","mode":"connect"}]\n'
        'c\n[SECRET_CARD: {"card_id":"s1","title":"Key",'
        '"target":{"kind":"creds_file","file":"x.json"},'
        '"fields":[{"key":"api_key","secret":true}]}]'
    )
    out = claude_tools.persist_cards(store, 7, text, source="readai")

    assert [r["kind"] for r in store.rows] == ["draft", "connect", "secret"]
    assert [r["draft_id"] for r in store.rows] == ["d1", "connect-clickup", "s1"]
    for marker in ("DRAFT_CARD", "CONNECT_CARD", "SECRET_CARD"):
        assert marker not in out
    assert "a" in out and "b" in out and "c" in out


def test_a_store_failure_never_costs_the_reply():
    """The card is the nice-to-have; the recap is the deliverable."""
    out = claude_tools.persist_cards(_Store(fail=True), 1, REPLY)
    assert "Read.AI's grant is dead" in out


def test_automation_delivery_routes_replies_through_the_parser():
    """The meeting path itself must call it — the helper existing is not enough."""
    store = _Store()
    out = automations._cards_out(store, 2872, REPLY, 99)

    assert "CONNECT_CARD" not in out
    assert [r["kind"] for r in store.rows] == ["connect"]
    assert store.rows[0]["source"] == automations.SOURCE
