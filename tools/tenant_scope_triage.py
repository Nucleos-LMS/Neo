#!/usr/bin/env python3
"""Tenant-scope triage: classify every public Store method by leak risk.

Phase 0 of the tenant-scope-enforcement plan. AST-walks
neo/core/storage.py, extracts the tables each Store method's SQL touches,
crosses them against the owner-bearing tables in the live schema, and emits
a worksheet (markdown + JSON) that Phase 1/2 burn down. Read-only: it never
writes the DB and never imports the app.

Buckets (one per method):
  scoped_existing  already overridden on ScopedStore
  red              touches an owner-bearing table, no owner signal anywhere
  owner_aware      touches owner-bearing tables but takes/filters an owner
  task_keyed       touches tables with no owner column whose rows belong to a
                   task/thread (task_number / thread_ts key) — scoping comes
                   transitively through an owner-gated get_task/thread lookup,
                   which must be verified per call, not assumed
  safe_candidate   touches only tenant-neutral tables (audit, then SAFE list)
  no_sql           no table references found (helpers, path/env utilities)

Usage:
  python3 tools/tenant_scope_triage.py [--db /path/state.db] [--json out.json]
                                       [--md out.md]
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from neo.core import paths  # noqa: E402  (stdlib-only)
STORAGE = REPO / "neo" / "core" / "storage.py"  # moved in E2 Batch 2

# Column names that mark a table as owner/tenant-bearing.
OWNER_COL_RE = re.compile(
    r"(owner_email|user_email|owner|requester_email|created_by|member_email"
    r"|approver_email|target_email|by_email|requester_id)$",
    re.I,
)
# A bare `email` column also counts (users, invites, connections...).
PLAIN_EMAIL = {"email"}

# Method params / SQL fragments that signal the method already thinks about
# an owner. Approximate on purpose — this is a triage sheet, not a proof.
OWNER_PARAM_RE = re.compile(
    r"^(owner_email|user_email|email|owner|created_by|requester|actor"
    r"|member_email|as_email)$",
    re.I,
)
OWNER_SQL_RE = re.compile(r"\b(owner_email|user_email|created_by|member_email)\b", re.I)

SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)
SQL_WRITE_RE = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b", re.I)
SQL_READ_RE = re.compile(r"\bSELECT\b", re.I)
SQL_KEYWORDS_SKIP = {"sqlite_master", "pragma_table_info"}


def strings_in(node: ast.AST) -> list[str]:
    """Every string literal under node, including f-string constant parts."""
    out: list[str] = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
    return out


def table_schema(db: Path) -> dict[str, list[str]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {
            t: [r[1] for r in con.execute(f"PRAGMA table_info({t})")] for t in tables
        }
    finally:
        con.close()


def classify(db_path: Path):
    tree = ast.parse(STORAGE.read_text())
    store_cls = scoped_cls = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name == "Store":
                store_cls = node
            elif node.name == "ScopedStore":
                scoped_cls = node
    if store_cls is None or scoped_cls is None:
        sys.exit("could not find Store/ScopedStore in storage.py")

    schema = table_schema(db_path)
    known_tables = set(schema)
    # FTS index tables scope with their content table.
    fts_alias = {t + "_fts": t for t in known_tables if t + "_fts" in known_tables}

    owner_tables = {
        t
        for t, cols in schema.items()
        if any(OWNER_COL_RE.search(c) or c.lower() in PLAIN_EMAIL for c in cols)
    }
    # No owner column, but rows hang off a task/thread that has one: content
    # tables (message bodies, summaries, read-state). Scoping is transitive —
    # legitimate ONLY when every caller goes through an owner-gated task/thread
    # lookup first, which Phase 2 must verify per method.
    transitive_tables = {
        t
        for t, cols in schema.items()
        if t not in owner_tables
        and any(
            re.search(r"(task_number|thread_ts|thread_key|task_ts)", c, re.I)
            for c in cols
        )
    }

    scoped_existing = {
        n.name
        for n in scoped_cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not n.name.startswith("_")
    }

    methods = {}
    for n in store_cls.body:
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if n.name.startswith("_"):
            continue
        blob = "\n".join(strings_in(n))
        raw_tables = set(SQL_TABLE_RE.findall(blob))
        tables = {
            fts_alias.get(t, t)
            for t in raw_tables
            if t.lower() not in SQL_KEYWORDS_SKIP
            and (t in known_tables or t in fts_alias)
        }
        params = {
            a.arg
            for a in list(n.args.args)
            + list(n.args.kwonlyargs)
            + list(n.args.posonlyargs)
            if a.arg != "self"
        }
        owner_signal = any(OWNER_PARAM_RE.match(p) for p in params) or bool(
            OWNER_SQL_RE.search(blob)
        )
        writes = bool(SQL_WRITE_RE.search(blob))
        reads = bool(SQL_READ_RE.search(blob))
        touches_owner = bool(tables & owner_tables)

        touches_transitive = bool(tables & transitive_tables)

        if n.name in scoped_existing:
            bucket = "scoped_existing"
        elif not tables:
            bucket = "no_sql"
        elif touches_owner and not owner_signal:
            bucket = "red"
        elif touches_owner:
            bucket = "owner_aware"
        elif touches_transitive:
            bucket = "task_keyed"
        else:
            bucket = "safe_candidate"

        methods[n.name] = {
            "bucket": bucket,
            "tables": sorted(tables),
            "owner_tables": sorted(tables & owner_tables),
            "transitive_tables": sorted(tables & transitive_tables),
            "owner_signal": owner_signal,
            "kind": ("rw" if writes and reads else "write" if writes else
                     "read" if reads else "none"),
            "line": n.lineno,
        }

    return methods, owner_tables, transitive_tables, scoped_existing, schema


def _print_violations(db: Path, since_days: float) -> None:
    """Read the scope_violations table written by ScopedStore.

    Deliberately raw sqlite rather than importing Store: the triage tool is
    read-only by design and must work against a db file from any box."""
    import sqlite3
    import time as _t
    since = int(_t.time() - since_days * 86400)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT method, kind, mode, where_from, hits, last_seen "
            "FROM scope_violations WHERE last_seen >= ? "
            "ORDER BY last_seen DESC", (since,),
        ).fetchall()
    except sqlite3.Error as e:
        print(f"no scope_violations table in {db}: {e}")
        return
    finally:
        con.close()
    if not rows:
        print(f"no scope violations in the last {since_days:g} days — "
              f"the only healthy result under NEO_SCOPE_ENFORCE=raise")
        return
    print(f"{len(rows)} violation site(s) in the last {since_days:g} days:")
    for m, kind, mode, where, hits, last in rows:
        when = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(last))
        print(f"  [{mode}/{kind}] Store.{m}  x{hits}  last {when}  from {where}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(paths.state_db_path()))
    ap.add_argument("--json", default=str(REPO / "docs" / "tenant_scope_triage.json"))
    ap.add_argument("--md", default=str(REPO / "docs" / "tenant-scope-triage.md"))
    ap.add_argument(
        "--violations", action="store_true",
        help="print RECORDED violations from the live db instead of "
             "re-classifying (the Phase 3 soak read; the journal needs "
             "adm/systemd-journal membership the service user lacks)",
    )
    ap.add_argument("--since-days", type=float, default=9.0,
                    help="window for --violations (default 9)")
    args = ap.parse_args()

    if args.violations:
        _print_violations(Path(args.db), args.since_days)
        return

    methods, owner_tables, transitive_tables, scoped_existing, schema = classify(
        Path(args.db)
    )

    buckets: dict[str, list[str]] = {}
    for name, info in sorted(methods.items()):
        buckets.setdefault(info["bucket"], []).append(name)

    out = {
        "generated_from": "tools/tenant_scope_triage.py",
        "store_public_methods": len(methods),
        "owner_tables": sorted(owner_tables),
        "transitive_tables": sorted(transitive_tables),
        "scoped_existing": sorted(scoped_existing),
        "counts": {b: len(v) for b, v in sorted(buckets.items())},
        "methods": methods,
    }
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(out, indent=2) + "\n")

    lines = [
        "# Tenant-scope triage worksheet",
        "",
        f"Generated by `tools/tenant_scope_triage.py` against the live schema. "
        f"{len(methods)} public `Store` methods; "
        f"{len(owner_tables)} owner-bearing tables.",
        "",
        "| bucket | count |",
        "|---|---|",
    ]
    for b, v in sorted(buckets.items()):
        lines.append(f"| {b} | {len(v)} |")
    lines += ["", "## Owner-bearing tables", ""]
    lines.append(", ".join(f"`{t}`" for t in sorted(owner_tables)))
    lines += ["", "## Transitively-owned tables (task/thread-keyed, no owner col)", ""]
    lines.append(", ".join(f"`{t}`" for t in sorted(transitive_tables)))
    for b in ("red", "task_keyed", "owner_aware", "safe_candidate", "no_sql",
              "scoped_existing"):
        if b not in buckets:
            continue
        lines += ["", f"## {b} ({len(buckets[b])})", ""]
        for name in buckets[b]:
            i = methods[name]
            tbl = ", ".join(
                i["owner_tables"] or i["transitive_tables"] or i["tables"]
            ) or "-"
            lines.append(f"- `{name}` ({i['kind']}, L{i['line']}) — {tbl}")
    Path(args.md).write_text("\n".join(lines) + "\n")

    print(json.dumps({"counts": out["counts"],
                      "owner_tables": len(owner_tables),
                      "methods": len(methods)}, indent=2))


if __name__ == "__main__":
    main()
