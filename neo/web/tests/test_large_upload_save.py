"""Chat attachments: 1 GB cap, streamed save, large-upload ledger."""
import io
import json

from neo.web.routes import api


class _Up:
    def __init__(self, name, data):
        self.filename = name
        self.file = io.BytesIO(data)


def _save(tmp_path, monkeypatch, uploads, cap=None, large=None):
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    monkeypatch.setattr(api, "_COPY_CHUNK", 7)
    if cap is not None:
        monkeypatch.setattr(api, "_MAX_UPLOAD_BYTES", cap)
    if large is not None:
        monkeypatch.setattr(api, "_LARGE_UPLOAD_BYTES", large)
    return api._save_task_attachments({"task_number": 1}, uploads)


def test_default_cap_is_one_gib():
    assert api._MAX_UPLOAD_BYTES == 1024 ** 3
    assert api._MAX_ATTACHMENT_BYTES == 25 * 1024 * 1024  # voice notes unchanged


def test_streams_and_ledgers_large_files(tmp_path, monkeypatch):
    out = _save(tmp_path, monkeypatch,
                [_Up("small.png", b"a" * 5), _Up("big.mov", b"b" * 50)],
                cap=100, large=20)
    att = tmp_path / "attachments"
    assert [p.split("/")[-1] for p in out] == ["small.png", "big.mov"]
    assert (att / "big.mov").read_bytes() == b"b" * 50
    rows = [json.loads(l) for l in (att / api.LARGE_UPLOAD_LEDGER).read_text().splitlines()]
    assert [r["file"] for r in rows] == ["big.mov"] and rows[0]["bytes"] == 50
    assert not list(att.glob("*.part"))


def test_over_cap_and_empty_are_dropped_cleanly(tmp_path, monkeypatch):
    out = _save(tmp_path, monkeypatch,
                [_Up("huge.mov", b"c" * 101), _Up("empty.txt", b"")], cap=100)
    att = tmp_path / "attachments"
    assert out == []
    assert not any(att.iterdir())


# ── free-space guard ─────────────────────────────────────────────

import errno as _errno
from collections import namedtuple as _nt

_U = _nt("_U", "total used free")


def _keep(monkeypatch, value):
    from neo.core import storage_settings as ss
    monkeypatch.setitem(ss.SHIPPED, "keep_free", value)
    ss.forget()


def _disk(monkeypatch, free, total=1000 * (1 << 30)):
    import shutil
    # conftest zeroes the floor for the suite; these tests pin the real one.
    _keep(monkeypatch, "10%, at least 10 GB")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _U(total, total - free, free))


def test_free_floor_is_the_storage_setting(monkeypatch):
    _keep(monkeypatch, "10%, at least 10 GB")
    assert api._upload_free_floor(1000 * (1 << 30)) == 100 * (1 << 30)
    assert api._upload_free_floor(48 * (1 << 30)) == 10 * (1 << 30)
    _keep(monkeypatch, "3 GB")
    assert api._upload_free_floor(1000 * (1 << 30)) == 3 * (1 << 30)


def test_low_disk_refuses_with_clear_reason(tmp_path, monkeypatch):
    _disk(monkeypatch, free=50 * (1 << 30))  # under the 100GB (10%) floor
    skipped = []
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    out = api._save_task_attachments({"task_number": 1}, [_Up("v.mov", b"x" * 10)], skipped)
    assert out == []
    assert skipped[0]["reason"] == api.LOW_SPACE_REASON
    assert not any((tmp_path / "attachments").iterdir()), "no .part left behind"
    detail = api._skipped_uploads_detail(skipped, 1)
    assert "Settings > Storage" in detail
    assert "again and resend" not in detail, "resending can't help a full disk"


def test_roomy_disk_saves(tmp_path, monkeypatch):
    _disk(monkeypatch, free=500 * (1 << 30))
    out = _save(tmp_path, monkeypatch, [_Up("v.mov", b"x" * 10)])
    assert len(out) == 1


def test_declared_size_counts_against_floor(tmp_path, monkeypatch):
    # 101GB free, floor 100GB: a part declaring 2GB must be refused up front.
    _disk(monkeypatch, free=101 * (1 << 30))
    up = _Up("big.mov", b"x" * 10)
    up.size = 2 * (1 << 30)
    skipped = []
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    assert api._save_task_attachments({"task_number": 1}, [up], skipped) == []
    assert skipped[0]["reason"] == api.LOW_SPACE_REASON


def test_floor_rechecked_while_streaming(tmp_path, monkeypatch):
    # Room at the start, then the disk fills mid-copy.
    calls = {"n": 0}

    def fake(path, incoming):
        calls["n"] += 1
        return calls["n"] > 1
    monkeypatch.setattr(api, "_would_breach_free_floor", fake)
    monkeypatch.setattr(api, "_FREE_CHECK_EVERY", 7)
    skipped = []
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    monkeypatch.setattr(api, "_COPY_CHUNK", 7)
    assert api._save_task_attachments({"task_number": 1}, [_Up("v.mov", b"x" * 50)], skipped) == []
    assert skipped[0]["reason"] == api.LOW_SPACE_REASON
    assert not any((tmp_path / "attachments").iterdir())


def test_enospc_maps_to_low_space_reason():
    assert api._is_no_space(OSError(_errno.ENOSPC, "No space left on device"))
    assert not api._is_no_space(OSError(_errno.EACCES, "denied"))
    assert not api._is_no_space(ValueError("x"))


def test_unmeasurable_disk_fails_open(tmp_path, monkeypatch):
    import shutil

    def boom(p):
        raise OSError("statvfs")
    monkeypatch.setattr(shutil, "disk_usage", boom)
    assert api._would_breach_free_floor(tmp_path, 10) is False


def test_enospc_mid_write_reports_low_space(tmp_path, monkeypatch):
    class _Full:
        def read(self, n):
            raise OSError(_errno.ENOSPC, "No space left on device")

        def seek(self, n):
            pass
    up = _Up("v.mov", b"")
    up.file = _Full()
    _disk(monkeypatch, free=500 * (1 << 30))
    skipped = []
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: tmp_path)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    assert api._save_task_attachments({"task_number": 1}, [up], skipped) == []
    assert skipped[0]["reason"] == api.LOW_SPACE_REASON
