"""Back-to-back browser steps share ONE recording card.

A task that ran four browser steps in a row used to stack four
serial player cards. The fix: constructing a ``BrowserRecorder`` with a
``run_id`` that already has a manifest RESUMES that run — frames and notes
append, numbering continues (nothing overwritten), the manifest flips back to
live so the card wakes up, and the draft id stays ``browser-<run>`` so no
second card is ever announced.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.domain import browser_recorder as br


def _manifest(d: Path, run: str) -> dict:
    return json.loads((d / f"bw_{run}.json").read_text())


def test_same_run_id_resumes_instead_of_restarting(tmp_path: Path) -> None:
    rec1 = br.BrowserRecorder(tmp_path, run_id="seq", title="Step one")
    rec1._add_frame(b"jpeg-1")
    rec1.note("first step")
    rec1.finish()

    m1 = _manifest(tmp_path, "seq")
    assert m1["live"] is False
    assert len(m1["frames"]) == 1

    rec2 = br.BrowserRecorder(tmp_path, run_id="seq")
    m2 = _manifest(tmp_path, "seq")
    # Live again, with the first segment intact — the card comes back to life.
    assert m2["live"] is True
    assert m2["outcome"] is None            # a fresh segment clears the verdict
    assert len(m2["frames"]) == 1
    assert m2["started_at"] == m1["started_at"]
    assert m2["title"] == "Step one"        # kept unless the resume renames it
    assert m2["notes"] == m1["notes"]

    rec2._add_frame(b"jpeg-2")
    rec2.finish()
    m3 = _manifest(tmp_path, "seq")
    assert [f["n"] for f in m3["frames"]] == ["bw_seq_00001.jpg", "bw_seq_00002.jpg"]
    assert (tmp_path / "bw_seq_00001.jpg").read_bytes() == b"jpeg-1"  # not clobbered
    assert (tmp_path / "bw_seq_00002.jpg").read_bytes() == b"jpeg-2"
    assert m3["live"] is False


def test_a_new_run_id_still_starts_fresh(tmp_path: Path) -> None:
    rec1 = br.BrowserRecorder(tmp_path, run_id="one")
    rec1._add_frame(b"x")
    rec1.finish()
    rec2 = br.BrowserRecorder(tmp_path, run_id="two")
    m = _manifest(tmp_path, "two")
    assert m["frames"] == []
    assert m["live"] is True


def test_a_still_saved_into_the_run_dir_joins_the_timeline(tmp_path: Path) -> None:
    """Stills ride the player: a script's own
    page.screenshot(path=…) into the run's directory becomes a timeline frame."""
    rec = br.BrowserRecorder(tmp_path, run_id="pens")
    (tmp_path / "step17-cart.png").write_bytes(b"\x89PNG")

    assert rec.still(tmp_path / "step17-cart.png") is True
    assert rec.still(tmp_path / "step17-cart.png") is True   # idempotent

    frames = _manifest(tmp_path, "pens")["frames"]
    assert [f["n"] for f in frames] == ["step17-cart.png"]


def test_a_still_refuses_what_is_not_a_still_of_this_run(tmp_path: Path) -> None:
    """Only an image saved into THIS run's own directory is adopted — a file
    anywhere else (a download dir, a crop built in /tmp) is a deliverable and
    must keep posting in the thread, and recorder artifacts /
    non-images are never re-adopted."""
    rec = br.BrowserRecorder(tmp_path, run_id="pens")
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "tickets.png").write_bytes(b"\x89PNG")
    (tmp_path / "receipt.pdf").write_bytes(b"%PDF")
    (tmp_path / "bw_pens_00001.jpg").write_bytes(b"\xff\xd8")

    assert rec.still(other / "tickets.png") is False
    assert rec.still(tmp_path / "receipt.pdf") is False
    assert rec.still(tmp_path / "bw_pens_00001.jpg") is False
    assert _manifest(tmp_path, "pens")["frames"] == []
