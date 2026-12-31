"""A recorded browser run reaches the thread as ONE player, never as photos.

One run shows one player. Regression: runs that had no card leaked into the
thread through the attachment backstop, which embedded their frames as inline
images because it had no way to know a ``bw_*.jpg`` is a recording and not a
deliverable.

So two guarantees, both tested here:
  1. Recorder artifacts (frames + manifest + the run's mp4) NEVER post as
     files — they belong to the player.
  2. Every manifest that lands gets exactly one ``browser-<run>`` card,
     deduped against a card the recorder or the model already posted.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.domain import browser_recorder as br
import neo.web.session_worker as sw


class FakeStore:
    def __init__(self):
        self.messages: list[dict] = []

    def append_vulcan_message(self, **kw) -> int:
        self.messages.append(dict(kw))
        return len(self.messages)

    def get_vulcan_draft(self, task_number: int, draft_id: str):
        for m in reversed(self.messages):
            if m.get("kind") == "draft" and m.get("draft_id") == draft_id:
                return m
        return None

    # cards
    def drafts(self) -> list[dict]:
        return [m for m in self.messages if m.get("kind") == "draft"]

    def bodies(self) -> list[str]:
        return [m.get("body", "") for m in self.messages if m.get("kind") != "draft"]


def _worker(tmp_path, store, monkeypatch):
    w = sw.SessionWorker(store=store, manager=SimpleNamespace(),
                         sock_path=str(tmp_path / "x.sock"))
    ws = tmp_path / "thread-web-abc"
    (ws / "attachments").mkdir(parents=True)
    monkeypatch.setattr(w, "_es", SimpleNamespace(_workspace_for=lambda task: ws))
    return w, ws / "attachments"


def _record(adir: Path, run: str, frames: int, *, video: str | None = None,
            title: str = "Acme sign-in") -> None:
    """Write what a real run leaves on disk: N frames + a manifest."""
    names = []
    for i in range(1, frames + 1):
        n = f"bw_{run}_{i:05d}.jpg"
        (adir / n).write_bytes(b"\xff\xd8jpeg")
        names.append(n)
    man = {"run": run, "title": title, "live": False,
           "frames": [{"n": n, "t": 0} for n in names], "notes": []}
    if video:
        man["video"] = video
        (adir / video).write_bytes(b"mp4")
    (adir / f"bw_{run}.json").write_text(json.dumps(man))


# --------------------------------------------------------------------------- #
# The naming rule                                                              #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", [
    "bw_acmedevice_00087.jpg",
    "bw_acmedevice_00001.JPEG",
    "bw_run-2_00500.jpeg",
    "bw_acmedevice.json",
])
def test_recorder_artifacts_are_recognised(name):
    assert br.is_recording_artifact(name)


@pytest.mark.parametrize("name", [
    "receipt.pdf", "final.png", "bw_acmedevice.mp4",
    "bwfinal.jpg", "screenshot_00087.jpg", "bw_notes.txt",
])
def test_real_deliverables_are_not_artifacts(name):
    """A deliverable must never be swallowed — this filter DROPS files, so
    over-matching loses the user a real attachment."""
    assert not br.is_recording_artifact(name)


def test_run_of_manifest():
    assert br.run_of_manifest("bw_acmedevice.json") == "acmedevice"
    assert br.run_of_manifest("bw_acmedevice_00087.jpg") is None
    assert br.run_of_manifest("notes.json") is None


# --------------------------------------------------------------------------- #
# The backstop                                                                 #
# --------------------------------------------------------------------------- #

def test_frames_never_post_as_photos_and_the_run_gets_one_card(tmp_path, monkeypatch):
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    _record(adir, "acmedevice", 111, video="run.mp4")
    (adir / "receipt.pdf").write_bytes(b"%PDF")

    w._post_unshared_attachments({"task_number": 2786}, {}, ["done."])

    # Exactly one player, for this run.
    cards = store.drafts()
    assert len(cards) == 1
    meta = json.loads(cards[0]["draft_meta_json"])
    assert meta == {"type": "browser", "run": "acmedevice",
                    "draft_id": "browser-acmedevice",
                    "manifest": "bw_acmedevice.json", "title": "Acme sign-in"}
    assert cards[0]["draft_id"] == "browser-acmedevice"

    # The links message carries the deliverable and NOTHING the player owns:
    # no frame, no manifest, and not the mp4 (the card's Video button has it).
    body = "\n".join(store.bodies())
    assert "receipt.pdf" in body
    assert "bw_acmedevice" not in body
    assert "run.mp4" not in body
    assert ".jpg" not in body


def test_a_pile_of_runs_posts_no_photos_at_all(tmp_path, monkeypatch):
    """Many runs, no deliverables. The thread should get players only —
    previously this was a dump of inline images."""
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    for i in range(13):
        _record(adir, f"acmedevice-{i}", 38)

    w._post_unshared_attachments({"task_number": 2786}, {}, [""])

    assert len(store.drafts()) == 13
    assert store.bodies() == []          # not one "📎 Files from this turn"


def test_a_run_already_carded_is_not_carded_twice(tmp_path, monkeypatch):
    """The recorder cards the run when it STARTS (so it is watchable live);
    the model may also emit the marker. Both land on browser-<run>, so this
    backstop must find them and stay quiet."""
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    store.append_vulcan_message(
        task_number=2786, author="echo", source="vulcan", kind="draft",
        draft_id="browser-acmedevice",
        draft_meta_json=json.dumps(br.card_meta("acmedevice")),
        now=int(time.time()),
    )
    _record(adir, "acmedevice", 40)

    w._post_unshared_attachments({"task_number": 2786}, {}, [""])

    assert len(store.drafts()) == 1
    assert store.bodies() == []


def test_deliverables_still_post_when_a_run_is_also_present(tmp_path, monkeypatch):
    """The backstop's own job (a run with deliverables) is untouched."""
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    _record(adir, "run1", 5)
    (adir / "export.png").write_bytes(b"\x89PNG")

    w._post_unshared_attachments({"task_number": 7}, {}, ["here you go"])

    body = "\n".join(store.bodies())
    assert "![export.png](/api/tasks/7/attachments/export.png)" in body


def test_a_timeline_still_rides_the_player_a_deliverable_still_posts(
        tmp_path, monkeypatch):
    """Stills ride the player, not the thread.

    A page.screenshot checkpoint of a recorded page was registered onto the
    run's timeline at capture time (social_browser wraps screenshot →
    recorder.still), so the manifest lists it and the backstop must leave it
    to the card — while an image on NO timeline is a deliverable (the
    export file) and posts exactly as before.
    """
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    _record(adir, "pens", 3)
    (adir / "step17-cart.png").write_bytes(b"\x89PNG")
    (adir / "export.png").write_bytes(b"\x89PNG")
    man = json.loads((adir / "bw_pens.json").read_text())
    man["frames"].append({"n": "step17-cart.png", "t": 1})
    (adir / "bw_pens.json").write_text(json.dumps(man))

    w._post_unshared_attachments({"task_number": 7}, {}, [""])

    body = "\n".join(store.bodies())
    assert "![export.png](/api/tasks/7/attachments/export.png)" in body
    assert "step17-cart.png" not in body


def test_a_broken_store_never_breaks_delivery(tmp_path, monkeypatch):
    """Carding is best-effort; a store error must not cost the user their
    files (the backstop exists precisely because delivery was being lost)."""
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    monkeypatch.setattr(
        store, "get_vulcan_draft",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone")))
    _record(adir, "run1", 3)
    (adir / "receipt.pdf").write_bytes(b"%PDF")

    w._post_unshared_attachments({"task_number": 7}, {}, [""])

    assert "receipt.pdf" in "\n".join(store.bodies())


# --------------------------------------------------------------------------- #
# The recorder's own card — the LIVE half                                      #
#                                                                              #
# Runs against a REAL store: _announce is wrapped in a bare except (a card must #
# never break a recording), so a signature drift here would be silent forever.  #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def live_task(tmp_path, monkeypatch):
    """A real Store with a real task row — minted through the store's own API
    so a schema change breaks the test loudly instead of drifting past it."""
    from neo.core.storage import Store  # noqa: PLC0415 — needs the sys.path above

    db = tmp_path / "state.db"
    store = Store(db)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    thread_ts = "web-00000000000000a4"
    tn, _ = store.get_or_create_task(
        thread_ts=thread_ts, session_uuid="uuid-1", conversation_id=None,
        local_task_id=None, user_message="connect Acme", now=int(time.time()),
        task_kind="dm_claude",
    )
    return SimpleNamespace(store=store, n=tn,
                           ws=tmp_path / f"thread-{thread_ts}" / "attachments")


def _cards(live) -> list[dict]:
    return [m for m in live.store.list_vulcan_messages(live.n)
            if m["kind"] == "draft"]


def test_recorder_cards_its_own_run_when_it_starts(live_task):
    """A run is watchable the moment it begins — the player does not wait for
    the turn to end, or for the model to remember a marker."""
    br.BrowserRecorder(live_task.ws, run_id="acmedevice", title="Acme sign-in")

    rows = _cards(live_task)
    assert len(rows) == 1
    assert rows[0]["draft_id"] == "browser-acmedevice"
    meta = json.loads(rows[0]["draft_meta_json"])
    assert meta["type"] == "browser"
    assert meta["run"] == "acmedevice"
    assert meta["manifest"] == "bw_acmedevice.json"
    assert meta["title"] == "Acme sign-in"


def test_recorder_does_not_double_card_a_resumed_run(live_task):
    br.BrowserRecorder(live_task.ws, run_id="acmedevice")
    br.BrowserRecorder(live_task.ws, run_id="acmedevice")

    assert len(_cards(live_task)) == 1


def test_recorder_outside_a_task_workspace_still_records(tmp_path, live_task):
    """The app sandbox has no task thread to post into. That is not an error:
    the recording still happens, and session_worker cards it at turn end."""
    rec = br.BrowserRecorder(tmp_path / "loose" / "attachments", run_id="x")
    assert (rec.dir / "bw_x.json").exists()
    assert _cards(live_task) == []


# --------------------------------------------------------------------------- #
# The renderer's copy of the naming rule                                       #
#                                                                              #
# Threads that already ran still carry frame embeds in their message bodies    #
# (nothing rewrites history), so the web app drops them at render time too.    #
# That rule is a filename CONVENTION duplicated in TS, not shared code — this  #
# runs the actual TSX regex under node and holds it to the Python one.         #
# --------------------------------------------------------------------------- #

MESSAGE_LIST_TSX = (REPO_ROOT / "web" / "src" / "components" / "live"
                    / "MessageList.tsx")

_SAMPLES = [
    "bw_acmedevice_00087.jpg", "bw_run-2_00500.jpeg", "bw_x_00001.JPG",
    "receipt.pdf", "final.png", "export.png", "bw_acmedevice.mp4",
    "screenshot_00087.jpg", "bwfinal.jpg",
]


@pytest.mark.skipif(not MESSAGE_LIST_TSX.exists(), reason="SPA not in tree")
def test_web_frame_filter_matches_the_python_rule():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    src = MESSAGE_LIST_TSX.read_text(encoding="utf-8")
    assert "FRAME_EMBED" in src, (
        "the renderer must still strip recorder frames from old message "
        "bodies — one old thread had dozens of inline photos"
    )
    script = (
        "const fs=require('fs');"
        f"const s=fs.readFileSync({str(MESSAGE_LIST_TSX)!r},'utf8');"
        r"const m=s.match(/^const FRAME_EMBED = (\/.*\/[a-z]*)$/m);"
        "if(!m){console.log('NOREGEX');process.exit(0)}"
        "const re=eval(m[1]);"
        f"const names={json.dumps(_SAMPLES)};"
        "console.log(JSON.stringify(names.map("
        "n=>re.test('!['+n+'](/api/tasks/7/attachments/'+n+')'))));"
    )
    out = subprocess.run([node, "-e", script], capture_output=True,
                         text=True, timeout=30).stdout.strip()
    assert out != "NOREGEX", "FRAME_EMBED is no longer a literal regex"
    web = json.loads(out)

    # A frame is a frame on both sides; a deliverable is never stripped by
    # either. (The manifest is not an embed, so it is out of scope here.)
    for name, stripped in zip(_SAMPLES, web):
        assert stripped is br.is_recording_artifact(name), name
