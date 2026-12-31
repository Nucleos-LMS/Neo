"""Scripts that belong to an APP, not to Neo's codebase.

Apps need to run something like Playwright code on the backend, in a
sandbox. Without this the runtime app layer (org_apps) is declarative
only — a record could say where a service lives and carry a tiny rule, and
nothing more. So every tool that needed a walker ended up as a commit to a repo that runs as root, behind
a promotion gate, for one org.

This module stores an app's automation SOURCE on the record side, versioned
and attributed. It never executes anything: execution is app_runner's job,
inside a systemd sandbox, as the requester, with egress limited to the app's
own domains. The two halves are deliberately separate files.

Who may write a script: the app's owner or a super admin (same rule as
`rules` and for the same reason — a wrong script has a destructive blast
radius). Everyone else reads it and suggests a change.
"""
from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from neo.domain import org_apps

MAX_SOURCE_BYTES = 64 * 1024
# Defence in depth only — the sandbox is the real boundary. These refuse the
# obviously hostile script at write time so the author hears it immediately.
_FORBIDDEN_IMPORTS = {"subprocess", "ctypes", "socket", "importlib", "multiprocessing",
                      "pty", "signal", "resource", "sys"}
_FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open"}
ALLOWED_KINDS = ("playwright-python", "python")
_ANY = object()         # record_run: the caller did not say which app it ran


def _conn() -> sqlite3.Connection:
    conn = org_apps._conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_automations ("
        " slug TEXT PRIMARY KEY,"
        " kind TEXT NOT NULL,"
        " version INTEGER NOT NULL,"
        " source TEXT NOT NULL,"
        " sha256 TEXT NOT NULL,"
        " updated_by TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL,"
        " note TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_automation_versions ("
        " slug TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,"
        " source TEXT NOT NULL, sha256 TEXT NOT NULL, updated_by TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL, note TEXT,"
        " PRIMARY KEY (slug, version))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_runs ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " slug TEXT NOT NULL, version INTEGER, requester TEXT, task_number INTEGER,"
        " device TEXT, status TEXT NOT NULL, summary TEXT, run_dir TEXT,"
        " started_at INTEGER NOT NULL, ended_at INTEGER)"
    )
    return conn


def lint_source(source: str) -> list[str]:
    """Refusals for a script, or []. Static and cheap — a first line, not the wall."""
    errs: list[str] = []
    if len(source.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        errs.append(f"script is over {MAX_SOURCE_BYTES // 1024} KB")
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [f"syntax error: {e.msg} (line {e.lineno})"]
    has_run = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""])
            for n in names:
                root = n.split(".")[0]
                if root in _FORBIDDEN_IMPORTS:
                    errs.append(f"import of `{root}` is not allowed in an app script")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in _FORBIDDEN_CALLS:
            errs.append(f"call to `{node.func.id}()` is not allowed — use app.read()/app.write()")
        elif isinstance(node, ast.FunctionDef) and node.name == "run":
            has_run = True
    if not has_run:
        errs.append("the script must define `def run(app):` — the runner calls it")
    return sorted(set(errs))


class AppGone(ValueError):
    """The app was deleted (and perhaps registered anew) in the meantime."""


def _same_app(conn: sqlite3.Connection, slug: str, stamp: tuple[str, int] | None) -> None:
    """Take the write lock, then refuse if ``slug`` is no longer the app
    ``stamp`` was read from. Holding the lock means a deletion cannot slip in
    between this check and the caller's insert."""
    conn.execute("BEGIN IMMEDIATE")
    if org_apps.record_stamp(slug, conn) != stamp:
        raise AppGone(f"app '{slug}' was deleted while this was going on")


def set_automation(slug: str, source: str, *, actor: str, kind: str = "playwright-python",
                   note: str = "") -> dict:
    actor = (actor or "").strip().lower()
    stamp = org_apps.record_stamp(slug)
    if not org_apps.can_manage(slug, actor):
        raise ValueError(f"only the owner of '{slug}' or a super admin can change its script")
    org_apps.require_may_steer(slug, actor)
    if org_apps.get_spec(slug) is None:
        raise ValueError(f"no app '{slug}'")
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"kind must be one of {ALLOWED_KINDS}")
    errs = lint_source(source)
    if errs:
        raise ValueError("script refused: " + "; ".join(errs))
    sha = hashlib.sha256(source.encode()).hexdigest()
    now = int(time.time())
    conn = _conn()
    try:
        _same_app(conn, slug, stamp)
        row = conn.execute("SELECT version FROM app_automations WHERE slug = ?", (slug,)).fetchone()
        version = (int(row["version"]) + 1) if row else 1
        conn.execute(
            "INSERT OR REPLACE INTO app_automations (slug, kind, version, source, sha256,"
            " updated_by, updated_at, note) VALUES (?,?,?,?,?,?,?,?)",
            (slug, kind, version, source, sha, actor, now, note or None))
        conn.execute(
            "INSERT INTO app_automation_versions (slug, version, kind, source, sha256,"
            " updated_by, updated_at, note) VALUES (?,?,?,?,?,?,?,?)",
            (slug, version, kind, source, sha, actor, now, note or None))
        org_apps.note_turn_change(conn, slug, "script")
        conn.commit()
    finally:
        conn.close()
    return {"slug": slug, "version": version, "sha256": sha, "updated_by": actor, "updated_at": now}


def code_digest(slug: str, spec: dict, source: str, kind: str) -> str:
    """Names what a run will do: this registration, this record, this script,
    and the ``kind`` that decides where and how it runs."""
    body = [list(org_apps.record_stamp(slug) or ()), {k: v for k, v in spec.items() if k != "port"}, source, kind]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def get_automation(slug: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM app_automations WHERE slug = ?", (slug,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def list_versions(slug: str) -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT version, kind, sha256, updated_by, updated_at, note FROM"
                            " app_automation_versions WHERE slug = ? ORDER BY version DESC",
                            (slug,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def record_run(slug: str, *, version: int | None, requester: str | None, task_number: int | None,
               device: str | None, status: str, summary: str = "", run_dir: str = "",
               stamp: tuple[str, int] | None | object = _ANY) -> int:
    """``stamp`` (org_apps.record_stamp, read when the run began) makes this
    raise AppGone when the app has been deleted since."""
    conn = _conn()
    try:
        if stamp is not _ANY:
            _same_app(conn, slug, stamp)  # type: ignore[arg-type]
        cur = conn.execute(
            "INSERT INTO app_runs (slug, version, requester, task_number, device, status,"
            " summary, run_dir, started_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (slug, version, requester, task_number, device, status, summary[:2000], run_dir,
             int(time.time())))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def finish_run(run_id: int, *, status: str, summary: str = "") -> None:
    conn = _conn()
    try:
        conn.execute("UPDATE app_runs SET status = ?, summary = ?, ended_at = ? WHERE id = ?",
                     (status, summary[:2000], int(time.time()), run_id))
        conn.commit()
    finally:
        conn.close()


def recent_runs(slug: str | None = None, limit: int = 20) -> list[dict]:
    conn = _conn()
    try:
        if slug:
            rows = conn.execute("SELECT * FROM app_runs WHERE slug = ? ORDER BY id DESC LIMIT ?",
                                (slug, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM app_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]
