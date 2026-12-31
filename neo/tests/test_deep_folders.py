"""A folder nested far deeper than Python's call limit is cleaned, not a crash."""
from __future__ import annotations

import os
import time

from neo.core import storage_files
from tools import box_hygiene


def _deep(top, levels=1500):
    top.mkdir()
    fd = os.open(top, os.O_RDONLY)
    for _ in range(levels):
        os.mkdir("dd", dir_fd=fd)
        below = os.open("dd", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(fd)
    return top


def test_remove_tree_takes_a_very_deep_folder(tmp_path):
    top = _deep(tmp_path / "deep")
    storage_files.remove_tree(top)
    assert not list(tmp_path.iterdir())


def test_the_temp_sweep_goes_on_after_a_very_deep_folder(tmp_path):
    old = time.time() - 9 * 86400
    for top in (_deep(tmp_path / "a-deep"), _deep(tmp_path / "b-deep", 3)):
        os.utime(top, (old, old))
    box_hygiene.sweep_tmp(tmp_path, max_age_days=2)
    assert not list(tmp_path.iterdir())


def test_a_link_is_not_followed(tmp_path):
    (tmp_path / "keep").mkdir()
    (tmp_path / "keep" / "f").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "keep")
    storage_files.delete_tree(tmp_path / "link")
    assert (tmp_path / "keep" / "f").exists()
