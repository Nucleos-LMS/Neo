#!/usr/bin/env python3
"""Read and write Neo's skills, which live in the database.

Two audiences, one table:

  * THE MODEL, mid-turn. A procedure skill is not composed into the prompt;
    the prompt carries a one-line index entry naming the trigger and this
    command. So ``skill.py read <name>`` is the other half of that index —
    if it is slow, wrong or absent, the body is simply unreachable and the
    procedure silently stops existing. It prints the body on stdout and
    nothing else.

  * A HUMAN or an admin turn, maintaining them: ``list``, ``save``,
    ``delete``, and the one-way ``import`` that lifts the legacy
    ``skills/**/*.md`` tree into rows.

Writes go through ``org_skills.save_skill``, so ``--as`` is not decoration:
it is the actor whose role decides whether this write is allowed at all
(your own skills, yes; a global one, super admin only).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent.parent) not in sys.path:  # neo.* lives at the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neo.core import org_skills  # noqa: E402


def _resolve_owner(value: str | None) -> str | None:
    """``--user`` accepts an email or the legacy directory slug."""
    if not value:
        return None
    return value if "@" in value else org_skills.email_for_slug(value)


def cmd_read(args) -> int:
    owner = _resolve_owner(args.user)
    skill = org_skills.get_skill(args.name, owner_email=owner)
    if skill is None:
        # Fall back to the file tree: during the import (and on any box where
        # it has not run) the body still lives on disk, and a procedure the
        # model cannot read is worse than a slow read.
        try:
            from neo.core import skills_loader as sl

            match = next((s for s in sl.iter_skills(user=args.user)
                          if s.name == args.name), None)
        except Exception:  # noqa: BLE001
            match = None
        if match is None:
            print(f"no skill named {args.name!r}"
                  + (f" for {owner}" if owner else ""), file=sys.stderr)
            return 1
        sys.stdout.write(match.body.rstrip() + "\n")
        return 0
    if not skill["enabled"]:
        print(f"skill {args.name!r} is disabled", file=sys.stderr)
        return 1
    sys.stdout.write(skill["body"].rstrip() + "\n")
    return 0


def cmd_list(args) -> int:
    owner = _resolve_owner(args.user)
    rows = org_skills.list_skills(owner_email=owner, scope=args.scope)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no skills in the database"
              + (f" for {owner}" if owner else "")
              + " — run `skill.py import --as <email>` to lift the files in")
        return 0
    for r in rows:
        flags = "" if r["enabled"] else " [disabled]"
        who = r["owner_email"] or "*"
        print(f"{r['name']:<28} {r['kind']:<10} {r['scope']:<6} {who}{flags}")
        if r["trigger"]:
            print(f"    when: {r['trigger']}")
    return 0


def cmd_save(args) -> int:
    body = (Path(args.body_file).read_text(encoding="utf-8")
            if args.body_file else sys.stdin.read())
    spec = {
        "name": args.name,
        "scope": args.scope or ("user" if args.user else "global"),
        "owner_email": _resolve_owner(args.user),
        "title": args.title or "",
        "body": body,
        "kind": args.kind,
        "trigger": args.trigger or "",
        "guardrail": args.guardrail or "",
        "applies_to": [s for s in (args.applies_to or "").split(",") if s],
        "priority": args.priority,
    }
    saved = org_skills.save_skill(spec, actor=args.actor)
    print(f"saved {saved['scope']}:{saved['owner_email'] or '*'}:{saved['name']}"
          f" ({saved['kind']}, {len(saved['body'])} bytes)")
    return 0


def cmd_delete(args) -> int:
    owner = _resolve_owner(args.user)
    gone = org_skills.delete_skill(
        args.name, scope=args.scope or ("user" if owner else "global"),
        owner_email=owner, actor=args.actor)
    print("deleted" if gone else "no such skill")
    return 0 if gone else 1


def cmd_import(args) -> int:
    report = org_skills.import_from_files(
        actor=args.actor,
        skills_dir=Path(args.dir) if args.dir else None,
        overwrite=args.overwrite,
    )
    print(f"imported {len(report['imported'])}, "
          f"skipped {len(report['skipped'])} (already rows), "
          f"failed {len(report['failed'])}")
    for name in report["imported"]:
        print(f"  + {name}")
    for item in report["failed"]:
        print(f"  ! {item['path']}: {item['error']}", file=sys.stderr)
    return 1 if report["failed"] else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="skill.py", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("read", help="print one skill's body (what the index line calls)")
    r.add_argument("name")
    r.add_argument("--user", help="owner email or legacy slug")
    r.set_defaults(func=cmd_read)

    l = sub.add_parser("list", help="list skills visible to a user")
    l.add_argument("--user")
    l.add_argument("--scope", choices=org_skills.SCOPES)
    l.add_argument("--json", action="store_true")
    l.set_defaults(func=cmd_list)

    s = sub.add_parser("save", help="create or update a skill (body on stdin)")
    s.add_argument("name")
    s.add_argument("--as", dest="actor", required=True, help="requester's email")
    s.add_argument("--user", help="owner email/slug; omit for a global skill")
    s.add_argument("--scope", choices=org_skills.SCOPES)
    s.add_argument("--title", default="")
    s.add_argument("--kind", choices=org_skills.KINDS, default="policy")
    s.add_argument("--trigger", default="", help="required for kind=procedure")
    s.add_argument("--guardrail", default="")
    s.add_argument("--applies-to", dest="applies_to", default="",
                   help="comma-separated surfaces, blank = all")
    s.add_argument("--priority", type=int, default=org_skills.DEFAULT_PRIORITY)
    s.add_argument("--body-file")
    s.set_defaults(func=cmd_save)

    d = sub.add_parser("delete", help="remove a skill")
    d.add_argument("name")
    d.add_argument("--as", dest="actor", required=True)
    d.add_argument("--user")
    d.add_argument("--scope", choices=org_skills.SCOPES)
    d.set_defaults(func=cmd_delete)

    i = sub.add_parser("import", help="lift skills/**/*.md into rows (idempotent)")
    i.add_argument("--as", dest="actor", required=True)
    i.add_argument("--dir", help="skills tree to read (default: NEO_SKILLS_DIR)")
    i.add_argument("--overwrite", action="store_true",
                   help="reset existing rows to what the files say")
    i.set_defaults(func=cmd_import)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
