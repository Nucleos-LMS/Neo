"""A browser run collapses to one line — unless you need to see it.

Alex: *"is app show video and screenshots of it running and can
that be an expandable option so it doesn't fill up the whole chat?"*

The recorder and replay player already existed; the card was just always
expanded at ~420px, so a few runs buried the conversation.

"Always collapsed" would be the wrong fix — it hides the two cases you
actually want open. Three rules instead, and each is asserted here because
they are behaviour, not styling:

  * a LIVE run is open (watching it is the point while it happens)
  * a FAILED run stays open, on its LAST frame — the failing step
  * a finished, successful run collapses to a summary line

The summary carries outcome, step count and duration, so the thread is
readable without expanding anything.
"""
from __future__ import annotations

from pathlib import Path

CARD = (Path(__file__).resolve().parents[2] / "web" / "src"
        / "components" / "live" / "BrowserRunCard.tsx")
REC = (Path(__file__).resolve().parents[2] / "neo" / "domain" / "browser_recorder.py")


def _card() -> str:
    return CARD.read_text()


def test_the_card_starts_collapsed():
    src = _card()
    assert "const [open, setOpen] = useState(false)" in src, (
        "collapsed must be the DEFAULT, not something the reader opts into"
    )


def test_live_and_failed_runs_open_themselves():
    src = _card()
    # A run you watched live also stays open when it ends (watchedLive).
    assert "setOpen(isLive || runFailed || watchedLive)" in src


def test_a_deliberate_click_is_never_overridden():
    """Auto-collapsing a card the reader just opened is worse than the
    flooding it fixes."""
    src = _card()
    assert "if (touched) return" in src
    assert "setTouched(true)" in src


def test_a_failed_run_lands_on_the_failing_step():
    src = _card()
    assert "if (runFailed && frames.length > 0) setIdx(frames.length - 1)" in src


def test_the_collapsed_summary_carries_what_you_would_expand_for():
    src = _card()
    head = src[src.index("{!open && ("):src.index("{/* Everything below")]
    assert "frames.length" in head, "step count"
    assert "fmt(totalMs)" in head, "duration"
    assert "man.error" in head, "the failure reason, when there is one"


def test_thumbnails_only_when_collapsed():
    """First and last frame — enough to recognise the run at a glance without
    paying 420px for it."""
    src = _card()
    assert "frames[0], frames[frames.length - 1]" in src
    assert "{!open && frames.length > 1 && (" in src


def test_video_is_a_download_not_an_autoplaying_element():
    src = _card()
    assert "?download=1" in src
    assert "<video" not in src, "a run card must not autoplay in a thread"


def test_the_player_is_gated_on_open():
    src = _card()
    assert "{open && (<>" in src


# --- the recorder has to say HOW a run ended -----------------------------------

def test_recorder_records_an_outcome():
    """Before this the manifest said only whether a run was still live, so a
    failure was indistinguishable from a success and every card had to be
    expanded to find out."""
    src = REC.read_text()
    assert 'outcome: str = "done"' in src
    assert '"outcome": getattr(self, "_outcome", None)' in src
    assert '"error": getattr(self, "_error", None)' in src


def test_an_unannotated_finish_is_still_a_success():
    """Every existing caller passes no outcome, and old manifests have no
    field at all — both must read as 'done', not 'failed'."""
    src = REC.read_text()
    assert 'outcome: str = "done"' in src
    card = _card()
    assert "man?.outcome === 'failed'" in card, (
        "absence must mean success; only an explicit 'failed' is a failure"
    )


# --- per-app default runtime --------------------------------------------------

def test_runtime_default_is_remembered_per_connection():
    """The picker existed but was per-sign-in state, so a site that MUST run on
    a real device (some sites refuse a server) had to be re-chosen every
    single time — and forgetting produced a confusing failure rather than a
    clear one."""
    st = (Path(__file__).resolve().parents[2] / "neo" / "core" / "storage.py").read_text()
    assert "CREATE TABLE IF NOT EXISTS connection_runtime" in st
    assert "def get_connection_runtime" in st
    assert "def set_connection_runtime" in st
    assert "def all_connection_runtime" in st


def test_a_stale_device_label_is_not_rejected_at_write_time():
    """Labels come and go as boxes are paired and retired. A stale one must
    degrade to "that device isn't reachable, pick another" at CONNECT time,
    not be refused when saved."""
    st = (Path(__file__).resolve().parents[2] / "neo" / "core" / "storage.py").read_text()
    body = st[st.index("def set_connection_runtime"):]
    body = body[:body.index("def all_connection_runtime")]
    assert "pick another" in body or "reachable" in body, (
        "the reasoning for not validating against a device list must be stated"
    )
    assert "len(r) > 80" in body, "shape is still checked"


def test_the_card_opens_on_the_remembered_runtime():
    card = (Path(__file__).resolve().parents[2] / "web" / "src"
            / "components" / "live" / "ConnectCard.tsx").read_text()
    assert "useState(defaultRuntime || 'auto')" in card
    assert "m.default_runtime" in card, "sourced from the card meta, no extra fetch"
    assert "setConnectionRuntime(slug, next)" in card, "a pick is remembered"
    assert ".catch(() => {})" in card, (
        "failing to persist a preference must never block the sign-in"
    )


def test_the_server_puts_the_default_in_the_card_meta():
    src = (Path(__file__).resolve().parents[2] / "neo" / "web" / "routes" / "tasks.py").read_text()
    assert "def _default_runtime_for(" in src
    assert src.count('["default_runtime"] = _default_runtime_for(') == 2, (
        "both connect-card enrichment sites, or one path silently loses it"
    )
