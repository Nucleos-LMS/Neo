#!/usr/bin/env python3
"""Strip "(Name, 2026-08-13)" style attribution from COMMENTS.

The leak gate reports these as person_name notes. A comment should give the
reason, not who asked and when. This removes only the attribution
parenthetical and the "Per Name, <date>:" lead-in, from comments, and nothing else.

Safety, because a scrub that edits code is worse than the note:
  * Python: only real `#` COMMENT tokens (tokenize) are touched, and after the edit
    the module's AST must be identical to the original's or the file is left alone.
  * JS/TS/CSS/etc: only lines that are wholly a comment (`//`, `*`, `/*`) are touched.
  * Strings and docstrings are never edited (a docstring may be a prompt).

    python3 tools/neo_scrub_comments.py PATH...          # dry run: list what would change
    python3 tools/neo_scrub_comments.py --write PATH...  # apply
    python3 tools/neo_scrub_comments.py --check PATH...  # exit 1 if anything is left to scrub
"""
from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from pathlib import Path

_NAME = r"[A-Z][A-Za-z'.-]+(?: [A-Z][A-Za-z'.-]+)?"
_DATE = r"(?:\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}(?:,? \d{4})?)"
# "(Dana, 2026-08-13)", "(Jordan Example, 2026-08-13, task 12)", "(per Dana, 2026-07-24)"
PAREN = re.compile(r"\s*\((?:[Pp]er )?" + _NAME + r",? " + _DATE + r"(?:[:,;][^()\n]{0,160})?\)")
# "Per Dana, 2026-06-09: " lead-in at the start of a sentence
PER = re.compile(r"\b[Pp]er " + _NAME + r",? " + _DATE + r":?\s*")

TEXT_EXT = {".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".mjs", ".cjs", ".sh", ".yaml", ".yml"}
SKIP_DIRS = {"node_modules", ".git", "dist", "vendor-cache", ".venv", "__pycache__"}


def scrub_text(text: str) -> str:
    out = PAREN.sub("", text)
    out = PER.sub("", out)
    return out


def _is_line_comment(stripped: str, ext: str) -> bool:
    if ext in {".sh", ".yaml", ".yml"}:
        return stripped.startswith("#")
    return stripped.startswith(("//", "*", "/*"))


def scrub_python(src: str) -> str | None:
    """New source, or None if unchanged / unsafe."""
    try:
        before = ast.dump(ast.parse(src))
        toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (SyntaxError, tokenize.TokenError):
        return None
    lines = src.splitlines(keepends=True)
    changed = False
    for t in toks:
        if t.type != tokenize.COMMENT:
            continue
        new = scrub_text(t.string)
        if new != t.string:
            (row, col), (erow, ecol) = t.start, t.end
            ln = lines[row - 1]
            head = ln[:col]
            if new.strip() == "#" and head.strip():
                # a trailing comment that was only attribution: drop it whole
                lines[row - 1] = head.rstrip() + ln[ecol:]
            else:
                lines[row - 1] = head + new.rstrip(" ") + ln[ecol:]
            changed = True
    if not changed:
        return None
    out = "".join(lines)
    try:
        if ast.dump(ast.parse(out)) != before:
            return None
    except SyntaxError:
        return None
    return out


def scrub_lines(src: str, ext: str) -> str | None:
    lines = src.splitlines(keepends=True)
    changed = False
    for i, ln in enumerate(lines):
        if _is_line_comment(ln.strip(), ext):
            new = scrub_text(ln)
            if new != ln:
                lines[i] = new
                changed = True
    return "".join(lines) if changed else None


def scrub_file(path: Path) -> str | None:
    try:
        src = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None
    if path.suffix == ".py":
        return scrub_python(src)
    if path.suffix in TEXT_EXT:
        return scrub_lines(src, path.suffix)
    return None


def walk(paths: list[str]):
    for p in map(Path, paths):
        if p.is_file():
            yield p
            continue
        for f in sorted(p.rglob("*")):
            if f.is_file() and not (SKIP_DIRS & set(f.parts)):
                yield f


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    n = 0
    for f in walk(a.paths):
        new = scrub_file(f)
        if new is None:
            continue
        n += 1
        print(f)
        if a.write:
            f.write_text(new, encoding="utf-8")
    print(f"scrub: {n} file(s) {'rewritten' if a.write else 'would change'}", file=sys.stderr)
    return 1 if (a.check and n) else 0


if __name__ == "__main__":
    sys.exit(main())
