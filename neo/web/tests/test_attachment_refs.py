"""A reply must never be stored linking an attachment that isn't
there. A broken image chip is a 404 for a file
missing from the task's attachments/ (never saved, saved elsewhere in the
workspace, or saved into an attachments/ subdir the route cannot serve)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web import attachment_refs as ar  # noqa: E402
from neo.web.routes import api as api_mod  # noqa: E402


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "thread-web-x"
    (ws / "attachments").mkdir(parents=True)
    return ws


def _served(ws: Path, name: str) -> bool:
    """What the real route would do with this filename."""
    return api_mod._attachment_file({"_ws": str(ws)}, name) is not None


def test_existing_attachment_is_untouched(tmp_path):
    ws = _ws(tmp_path)
    (ws / "attachments" / "nl2_top.png").write_bytes(b"png")
    text = "Here.\n\n![Top](/api/tasks/4338/attachments/nl2_top.png)"
    assert ar.resolve(text, 4338, ws) == text


def test_never_saved_image_becomes_a_visible_note(tmp_path):
    # The exact shape of a real message.
    ws = _ws(tmp_path)
    text = ("Done.\n\n![Phone](/api/tasks/4338/attachments/hv_phone.png)\n"
            "![Desktop](/api/tasks/4338/attachments/hv_desk.png)")
    out = ar.resolve(text, 4338, ws)
    assert "/attachments/hv_phone.png" not in out
    assert "/attachments/hv_desk.png" not in out
    assert "*(image missing: hv_phone.png)*" in out
    assert "*(image missing: hv_desk.png)*" in out


def test_missing_file_link_keeps_label(tmp_path):
    ws = _ws(tmp_path)
    out = ar.resolve("[the report](/api/tasks/7/attachments/r.pdf)", 7, ws)
    assert out == "the report *(file missing: r.pdf)*"


def test_file_saved_elsewhere_in_workspace_is_copied_in(tmp_path):
    # A file can be written elsewhere in the workspace, outside attachments/.
    ws = _ws(tmp_path)
    (ws / "shots").mkdir()
    (ws / "shots" / "hv_phone.png").write_bytes(b"real-bytes")
    text = "![Phone](/api/tasks/4338/attachments/hv_phone.png)"
    assert ar.resolve(text, 4338, ws) == text
    assert (ws / "attachments" / "hv_phone.png").read_bytes() == b"real-bytes"


def test_subdir_link_is_flattened_to_a_servable_name(tmp_path, monkeypatch):
    # attachments/crops/x.png is a subdirectory path, which the route refuses.
    ws = _ws(tmp_path)
    (ws / "attachments" / "crops").mkdir()
    (ws / "attachments" / "crops" / "2_page-1.png").write_bytes(b"f")
    out = ar.resolve(
        "![f](/api/tasks/12/attachments/crops/2_page-1.png)", 12, ws)
    assert out == "![f](/api/tasks/12/attachments/2_page-1.png)"
    monkeypatch.setattr(api_mod, "_resolve_workspace", lambda t: Path(t["_ws"]))
    assert _served(ws, "2_page-1.png")


def test_name_clash_with_different_bytes_does_not_overwrite(tmp_path):
    ws = _ws(tmp_path)
    (ws / "attachments" / "a").mkdir()
    (ws / "attachments" / "a" / "x.png").write_bytes(b"new")
    (ws / "attachments" / "x.png").write_bytes(b"old")
    out = ar.resolve("![x](/api/tasks/1/attachments/a/x.png)", 1, ws)
    assert out == "![x](/api/tasks/1/attachments/a-x.png)"
    assert (ws / "attachments" / "x.png").read_bytes() == b"old"


def test_other_tasks_links_and_absolute_host_and_query(tmp_path):
    ws = _ws(tmp_path)
    other = "![o](/api/tasks/99/attachments/nothere.png)"
    assert ar.resolve(other, 1, ws) == other
    out = ar.resolve(
        "![a](https://neo.example.test/api/tasks/1/attachments/gone.png?sig=abc)", 1, ws)
    assert out == "*(image missing: gone.png)*"


def test_never_escapes_the_workspace(tmp_path):
    ws = _ws(tmp_path)
    (tmp_path / "secret.png").write_bytes(b"s")  # outside the workspace
    os.symlink(tmp_path / "secret.png", ws / "link.png")
    out = ar.resolve("![s](/api/tasks/1/attachments/secret.png)", 1, ws)
    assert "missing" in out and not (ws / "attachments" / "secret.png").exists()
    out = ar.resolve("![s](/api/tasks/1/attachments/link.png)", 1, ws)
    assert "missing" in out
    out = ar.resolve("![s](/api/tasks/1/attachments/..%2F..%2Fsecret.png)", 1, ws)
    assert "/attachments/..%2F" not in out


def test_fails_open(tmp_path):
    assert ar.resolve("![a](/api/tasks/1/attachments/x.png)", 1, tmp_path / "nope") \
        == "![a](/api/tasks/1/attachments/x.png)"
    assert ar.resolve("", 1, tmp_path) == ""


def test_deliver_neo_reply_stores_resolved_text(tmp_path, monkeypatch):
    """The regression test that would have caught 4338/110560: the stored
    body of a delivered reply never links a file that isn't served."""
    from neo.web.routes import tasks as tasks_mod

    ws = _ws(tmp_path)
    (ws / "attachments" / "ok.png").write_bytes(b"ok")
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: ws)
    stored: list[str] = []

    class _Store:
        def __getattr__(self, name):
            def _noop(*a, **k):
                if name == "append_vulcan_message":
                    stored.append(k.get("body") or "")
                if name in ("list_vulcan_messages", "list_vulcan_drafts"):
                    return []
                return None
            return _noop

    task = {"task_number": 4338, "status": "pending", "owner_email": "x@example.com"}
    text = ("Shots.\n\n![Phone](/api/tasks/4338/attachments/hv_phone.png)\n"
            "![Ok](/api/tasks/4338/attachments/ok.png)")
    try:
        tasks_mod._deliver_neo_reply(_Store(), task, text, status_refs={},
                                     group_kinds=set(), turn_started_at=0)
    except Exception:  # noqa: BLE001 — later post-processing may need a real store
        pass
    assert stored, "reply was never stored"
    body = stored[0]
    assert "/attachments/hv_phone.png" not in body
    assert "*(image missing: hv_phone.png)*" in body
    assert "![Ok](/api/tasks/4338/attachments/ok.png)" in body
