#!/usr/bin/env python3
"""Apply a write that the foreground limit refused and rescued.

When a turn's Write / Edit / MultiEdit is refused
past the foreground limit, ``neo.core.foreground_budget.rescue`` saves its
full input under ``<workspace>/.neo-rescued/``. The refusal tells the model
to apply it from a DETACHED worker with this script:

    python3 neo/core/rescued_apply.py <rescued-file> <target>   # a Write
    python3 neo/core/rescued_apply.py <rescued.json>            # an edit

STDLIB ONLY and runnable by path (no ``neo`` import, no repo cwd needed), so
it works from any detach job. Exit 0 = applied, 1 = could not apply (the
reason is printed; the target is left untouched), 2 = bad usage.

An edit is applied exactly like the tool would have: ``old_string`` must
occur (exactly once unless ``replace_all``); MultiEdit edits apply in order,
all or nothing. The target is written atomically (temp file + rename) and
keeps its mode.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile


class ApplyError(Exception):
    pass


def _atomic_write(path: str, data: bytes) -> None:
    # Write THROUGH a symlinked target, like the Write/Edit tools do, rather
    # than replacing the link with a regular file.
    path = os.path.realpath(path)
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    mode = None
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".rescued-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _replace(text: str, old: str, new: str, replace_all: bool, where: str) -> str:
    if not isinstance(old, str) or not isinstance(new, str):
        raise ApplyError(f"{where}: old_string/new_string missing")
    if old == "":
        raise ApplyError(f"{where}: empty old_string")
    n = text.count(old)
    if n == 0:
        raise ApplyError(f"{where}: old_string not found in the target")
    if n > 1 and not replace_all:
        raise ApplyError(f"{where}: old_string occurs {n} times; not unique "
                         "(replace_all was false)")
    return text.replace(old, new) if replace_all else text.replace(old, new, 1)


def apply_edit(record: dict) -> str:
    """Apply one rescued edit record. Returns the target path."""
    tool = str(record.get("tool") or "")
    ti = record.get("input") or {}
    target = record.get("target") or ti.get("file_path") or ti.get("path")
    if not target:
        raise ApplyError("the record names no target")
    if tool in ("Write", "write_file"):
        content = ti.get("content")
        if not isinstance(content, str):
            raise ApplyError("Write record has no string content")
        _atomic_write(target, content.encode("utf-8", "surrogatepass"))
        return target
    if tool not in ("Edit", "edit_file", "MultiEdit"):
        raise ApplyError(f"cannot apply a {tool or 'unknown'} record automatically; "
                         "open the JSON and apply it by hand")
    try:
        with open(target, "r", encoding="utf-8", newline="") as f:
            text = f.read()
    except FileNotFoundError:
        raise ApplyError(f"target does not exist: {target}") from None
    if tool == "MultiEdit":
        edits = ti.get("edits") or []
        if not edits:
            raise ApplyError("MultiEdit record has no edits")
        for i, e in enumerate(edits, 1):
            text = _replace(text, e.get("old_string"), e.get("new_string"),
                            bool(e.get("replace_all")), f"edit {i}")
    else:
        text = _replace(text, ti.get("old_string"), ti.get("new_string"),
                        bool(ti.get("replace_all")), "edit")
    _atomic_write(target, text.encode("utf-8", "surrogatepass"))
    return target


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) not in (1, 2) or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 2
    src = argv[0]
    try:
        if len(argv) == 2:
            # A rescued Write: the file IS the content. Copy it byte for byte.
            with open(src, "rb") as f:
                data = f.read()
            _atomic_write(argv[1], data)
            print(f"applied: wrote {len(data)} bytes to {argv[1]}")
            return 0
        with open(src, "r", encoding="utf-8") as f:
            record = json.load(f)
        target = apply_edit(record)
        print(f"applied: {record.get('tool')} to {target}")
        return 0
    except ApplyError as e:
        print(f"NOT applied: {e}")
        return 1
    except (OSError, ValueError) as e:
        print(f"NOT applied: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
