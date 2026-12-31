#!/usr/bin/env python3
"""Import / export / verify an org's settings + skills + data rows.

Per-org facts (who the primary user is, which mail domains are staff, phone
numbers, Slack ids, provisioned identities, aliases, the assistant's name) do
not live in code. They live in the state DB, and an org carries them between
deployments as one JSON BUNDLE:

    {
      "org_config": {"<key>": <value>, ...},           # neo.core.org_config
      "skills":     [{"name", "scope", "owner_email", "title", "body",
                      "kind", "trigger", "guardrail", ...}, ...],
      "rows": {
        "org_rows":     [{"kind", "key", "value": {...}}, ...],
        "user_aliases": [{"alias", "canonical", "source"}, ...],
        "org_apps":     [{<org_apps spec>, "owner": "<email>"}, ...]
      }
    }

Commands
    apply  BUNDLE [--dry-run] [--as EMAIL]   write the bundle into the DB
    verify BUNDLE                            DB matches the bundle? + registry
                                             keys with no value anywhere
    export [-o OUT]                          dump this DB as a bundle
    bundle SEED.jsonl... [-o OUT]            fold swarm seed.jsonl lines into
                                             one bundle (later lines win)
    providers [--apply --as EMAIL]           lift this install's sign-in apps
                                             (env / creds-dir client files)
                                             into org settings + vault secrets;
                                             dry run unless --apply

``--db PATH`` (or NEO_STATE_DB) picks the database; default is the one
the services use. The bundle holds org data, not secrets: any value shaped
like ``<REDACTED-SECRET...>`` is refused on apply (rotate it and enter it
through the vault instead).

Exit codes: 0 ok, 1 verify found a difference, 2 bad input.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

_ALIAS_DDL = (
    "CREATE TABLE IF NOT EXISTS user_aliases ("
    " alias TEXT PRIMARY KEY, canonical TEXT NOT NULL, source TEXT,"
    " added_at INTEGER)"
)
_REDACTED = "<REDACTED-SECRET"


def _boot(db: str | None) -> None:
    """Point every module at one DB BEFORE importing them."""
    if db:
        os.environ["NEO_STATE_DB"] = str(Path(db).resolve())
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))


def _db_path() -> Path:
    from neo.core import org_config
    return org_config._db_path()


def _load(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"org_seed: cannot read bundle {path}: {e}")
    if not isinstance(data, dict):
        raise SystemExit("org_seed: bundle must be a JSON object")
    data.setdefault("org_config", {})
    data.setdefault("skills", [])
    rows = data.setdefault("rows", {})
    rows.setdefault("org_rows", [])
    rows.setdefault("user_aliases", [])
    rows.setdefault("org_apps", [])
    return data


def _has_redacted(v) -> bool:
    if isinstance(v, str):
        return v.startswith(_REDACTED)
    if isinstance(v, dict):
        return any(_has_redacted(x) for x in v.values())
    if isinstance(v, list):
        return any(_has_redacted(x) for x in v)
    return False


def _alias_key(a: str) -> str:
    try:
        from neo.core.storage import _norm_alias_key
        return _norm_alias_key(a)
    except Exception:  # noqa: BLE001
        return " ".join((a or "").lower().split())


def _ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)


def _db_aliases(path: Path) -> dict[str, str]:
    conn = _ro(path)
    if conn is None:
        return {}
    try:
        return {a: c for a, c in conn.execute("SELECT alias, canonical FROM user_aliases")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


# --------------------------------------------------------------------- apply
def cmd_apply(args) -> int:
    _boot(args.db)
    from neo.core import org_config, org_rows
    b = _load(args.bundle)
    problems = []
    for k, v in b["org_config"].items():
        if k not in org_config.REGISTRY:
            problems.append(f"org_config: unknown key {k!r}")
        elif _has_redacted(v):
            problems.append(f"org_config: {k} is a redacted secret; enter it via the vault")
        else:
            try:
                org_config.coerce(k, v)
            except Exception as e:  # noqa: BLE001
                problems.append(f"org_config: {k}: {e}")
    for r in b["rows"]["org_rows"]:
        if r.get("kind") not in org_rows.KINDS or not r.get("key") or not isinstance(r.get("value"), dict):
            problems.append(f"org_rows: bad row {r!r:.80}")
        elif _has_redacted(r["value"]):
            problems.append(f"org_rows: {r['kind']}/{r['key']} carries a redacted secret")
    for a in b["rows"]["user_aliases"]:
        if not a.get("alias") or "@" not in (a.get("canonical") or ""):
            problems.append(f"user_aliases: bad row {a!r:.80}")
    for s in b["skills"]:
        if not s.get("name") or not s.get("body"):
            problems.append(f"skills: a skill needs name and body ({s.get('name')!r})")
    for a in b["rows"]["org_apps"]:
        if not a.get("slug") or "@" not in (a.get("owner") or ""):
            problems.append(f"org_apps: a row needs slug and owner ({a.get('slug')!r})")
        elif _has_redacted(a):
            problems.append(f"org_apps: {a['slug']} carries a redacted secret")
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 2

    path = _db_path()
    print(f"target DB: {path}{'  (dry run, nothing written)' if args.dry_run else ''}")
    for k, v in sorted(b["org_config"].items()):
        cur = org_config.get(k)
        tag = "same" if cur == org_config.coerce(k, v) else "set"
        print(f"  org_config {tag:4} {k}")
        if not args.dry_run and tag == "set":
            org_config.set(k, v, by=args.actor)
    for r in b["rows"]["org_rows"]:
        print(f"  org_rows   put  {r['kind']}/{r['key']}")
        if not args.dry_run:
            org_rows.put(r["kind"], r["key"], r["value"], by=args.actor)
    have = _db_aliases(path)
    new_aliases = []
    for a in b["rows"]["user_aliases"]:
        key = _alias_key(a["alias"])
        tag = "same" if have.get(key) == a["canonical"].lower() else "add"
        print(f"  alias      {tag:4} {key}")
        if tag == "add":
            new_aliases.append((key, a["canonical"].strip().lower(), a.get("source") or "org_seed"))
    if new_aliases and not args.dry_run:
        conn = sqlite3.connect(str(path), timeout=15)
        try:
            with conn:
                conn.execute(_ALIAS_DDL)
                conn.executemany(
                    "INSERT INTO user_aliases (alias, canonical, source, added_at) "
                    "VALUES (?,?,?,?) ON CONFLICT(alias) DO UPDATE SET "
                    "canonical=excluded.canonical, source=excluded.source",
                    [(k, c, s, int(time.time())) for k, c, s in new_aliases])
        finally:
            conn.close()
    refused: list[str] = []
    if b["rows"]["org_apps"]:
        from neo.domain import org_apps
        if not args.dry_run:                 # a new database has no settings yet, and
            org_config.ensure_table(path)    # without them no site can be checked
        for a in b["rows"]["org_apps"]:
            spec = {k: v for k, v in a.items() if k not in ("owner", "visibility")}
            tag = "same" if org_apps.get_spec(a["slug"]) is not None else "add"
            print(f"  org_apps   {tag:4} {a['slug']}")
            if not args.dry_run and tag == "add":
                try:
                    org_apps.add_app(spec, created_by=a["owner"],
                                     visibility=a.get("visibility") or "private")
                except ValueError as e:  # one refused app never costs the rest
                    refused.append(a["slug"])
                    print(f"  org_apps   REFUSED {a['slug']}: {e}", file=sys.stderr)
    if b["skills"]:
        from neo.core import org_skills
        for s in b["skills"]:
            print(f"  skill      save {s.get('scope') or 'global'}:{s.get('owner_email') or '*'}:{s['name']}")
            if not args.dry_run:
                spec = {"scope": "global", **s}
                org_skills.save_skill(spec, actor=args.actor)
    return 1 if refused else 0


# -------------------------------------------------------------------- verify
def cmd_verify(args) -> int:
    _boot(args.db)
    from neo.core import org_config, org_rows
    b = _load(args.bundle)
    diffs = []
    for k, v in sorted(b["org_config"].items()):
        if k not in org_config.REGISTRY:
            diffs.append(f"org_config {k}: not a registry key")
            continue
        if _has_redacted(v):
            continue
        if org_config.get(k) != org_config.coerce(k, v):
            diffs.append(f"org_config {k}: DB differs from bundle")
    for r in b["rows"]["org_rows"]:
        got = {x["key"]: x for x in org_rows.list_rows(r["kind"])}.get(r["key"])
        want = {**r["value"], "key": r["key"]}
        if got != json.loads(json.dumps(want, sort_keys=True)):
            diffs.append(f"org_rows {r['kind']}/{r['key']}: missing or different")
    have = _db_aliases(_db_path())
    for a in b["rows"]["user_aliases"]:
        if have.get(_alias_key(a["alias"])) != a["canonical"].strip().lower():
            diffs.append(f"user_aliases {_alias_key(a['alias'])}: missing or different")
    if b["rows"]["org_apps"]:
        from neo.domain import org_apps
        for a in b["rows"]["org_apps"]:
            if org_apps.get_spec(a["slug"]) is None:
                diffs.append(f"org_apps {a['slug']}: missing")
    if b["skills"]:
        from neo.core import org_skills
        for s in b["skills"]:
            got = org_skills.get_skill(s["name"], owner_email=s.get("owner_email"),
                                       scope=s.get("scope") or "global")
            if not got or (got.get("body") or "").strip() != s["body"].strip():
                diffs.append(f"skill {s['name']}: missing or different")
    # Keys the code reads whose default is empty and that nobody has set:
    # the feature behind each one is OFF (neutral degrade) until configured.
    unset = []
    for k, spec in sorted(org_config.REGISTRY.items()):
        default = spec[1]
        if default in ("", None, [], {}) and k not in b["org_config"] and not org_config.get(k):
            unset.append(k)
    for d in diffs:
        print("DIFF  " + d)
    for k in unset:
        print(f"UNSET {k}  ({org_config.REGISTRY[k][2][:70]})")
    print(f"{len(diffs)} difference(s), {len(unset)} unset key(s) with empty default")
    return 1 if diffs else 0


# -------------------------------------------------------------------- export
def cmd_export(args) -> int:
    _boot(args.db)
    from neo.core import org_config, org_rows
    path = _db_path()
    out = {"org_config": {}, "skills": [], "rows": {"org_rows": [], "user_aliases": []}}
    for k, spec in sorted(org_config.REGISTRY.items()):
        v = org_config.get(k)
        if v != spec[1]:
            out["org_config"][k] = v
    for kind in org_rows.KINDS:
        for r in org_rows.list_rows(kind):
            key = r.pop("key")
            out["rows"]["org_rows"].append({"kind": kind, "key": key, "value": r})
    conn = _ro(path)
    if conn is not None:
        try:
            for a, c, s in conn.execute(
                    "SELECT alias, canonical, source FROM user_aliases ORDER BY alias"):
                out["rows"]["user_aliases"].append({"alias": a, "canonical": c, "source": s})
        except sqlite3.Error:
            pass
        try:
            conn.row_factory = sqlite3.Row
            for r in conn.execute("SELECT * FROM org_skills ORDER BY scope, owner_email, name"):
                d = dict(r)
                out["skills"].append({
                    "name": d.get("name"), "scope": d.get("scope"),
                    "owner_email": d.get("owner_email") or None,
                    "title": d.get("title") or "", "body": d.get("body") or "",
                    "kind": d.get("kind") or "policy",
                    "trigger": d.get("trigger_text") or "",
                    "guardrail": d.get("guardrail") or "",
                    "applies_to": json.loads(d.get("applies_to") or "[]"),
                    "priority": d.get("priority") or 0,
                })
        except (sqlite3.Error, ValueError):
            pass
        finally:
            conn.close()
    text = json.dumps(out, indent=2, sort_keys=True, default=str) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(text)
    return 0


# -------------------------------------------------------------------- bundle
def cmd_bundle(args) -> int:
    out = {"org_config": {}, "skills": [], "rows": {"org_rows": [], "user_aliases": [], "org_apps": []}}
    rows: dict = {}
    aliases: dict = {}
    skills: dict = {}
    apps: dict = {}
    conflicts: list[str] = []

    def _put(bucket: dict, key, val, where: str, label: str) -> None:
        if key in bucket and bucket[key][0] != val:
            conflicts.append(f"{label} {key}: {bucket[key][1]} vs {where} (later wins)")
        bucket[key] = (val, where)
    for path in args.seeds:
        for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError:
                print(f"{path}:{n}: not JSON, skipped", file=sys.stderr)
                continue
            kind, key, val = d.get("kind"), d.get("key"), d.get("value")
            where = f"{path}:{n}"
            if kind == "org_config":
                _put(out["org_config"], key, val, where, "org_config")
            elif kind == "skill":
                spec = val if isinstance(val, dict) else {"name": key, "body": val}
                spec.setdefault("name", key)
                _put(skills, spec["name"], spec, where, "skill")
            elif kind == "row" and d.get("table") == "user_aliases":
                _put(aliases, key, val, where, "user_alias")
            elif kind == "row" and d.get("table") == "org_rows":
                k2, _, k3 = str(key).partition("/")
                _put(rows, (k2, k3), {"kind": k2, "key": k3, "value": val}, where, "org_row")
            elif kind == "row" and d.get("table") == "org_apps" and isinstance(val, dict):
                _put(apps, val.get("slug"), val, where, "org_app")
            else:
                print(f"{path}:{n}: kind/table {kind}/{d.get('table')} not bundled", file=sys.stderr)
    out["org_config"] = {k: v for k, (v, _w) in out["org_config"].items()}
    out["skills"] = [v for v, _w in skills.values()]
    out["rows"]["org_rows"] = [v for v, _w in rows.values()]
    out["rows"]["user_aliases"] = [v for v, _w in aliases.values()]
    out["rows"]["org_apps"] = [v for v, _w in apps.values()]
    for c in conflicts:
        print(f"CONFLICT {c}", file=sys.stderr)
    text = json.dumps(out, indent=2, sort_keys=True) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------------------
# providers: env/file -> org settings + vault (slice 5)
# ---------------------------------------------------------------------------

#: Bot tokens that live in env on older installs: (record slug, credential,
#: env name). They move to the vault as ``app:<slug>:<cred>``, which
#: slack_api.bot_token() already reads first.
_ENV_APP_TOKENS = (("slack", "bot", "SLACK_BOT_TOKEN", "xoxb-"),)


def provider_plan() -> list[dict]:
    """What ``providers --apply`` would write. Each step is
    {"kind": "setting"|"secret", "name", "source", "value"}; ``value`` is
    internal (never printed). A setting or secret that is already set is
    never in the plan, so a second run is a no-op."""
    from neo.core import conn_providers as cp
    from neo.core.conn_providers import microsoft as ms
    steps: list[dict] = []

    def want_setting(key: str, value: str, source: str) -> None:
        value = str(value or "").strip()
        if value and not cp.setting(key):
            steps.append({"kind": "setting", "name": key, "source": source, "value": value})

    def want_secret(name: str, value: str, source: str) -> None:
        value = str(value or "").strip()
        if name and value and not cp.system_secret(name):
            steps.append({"kind": "secret", "name": name, "source": source, "value": value})

    for p in cp.all_providers():
        # Only what SIGN-IN reads today (signin_app's sources), so moving a
        # value into settings never turns on a sign-in that was off: a stray
        # legacy client file stays out of the plan.
        app, secret = cp._resolve(p.id, cp._signin_files(p.id))
        if app.client_id and app.source in ("env", "file"):
            want_setting(f"oauth_{p.id}_client_id", app.client_id, app.source)
        want_secret(p.secret_name, secret, "env/file")
    tenant = ms.app_only(files=False)[0]  # sign-in reads settings/env only
    if tenant and tenant != "common":
        want_setting("oauth_microsoft_tenant", tenant, "env/file")
    from neo.core import app_secrets
    for slug, cred, env_name, prefix in _ENV_APP_TOKENS:
        tok = (os.environ.get(env_name) or "").strip()
        if not tok.startswith(prefix) or any(c.isspace() for c in tok):
            continue  # wrong shape: org_token would ignore it anyway
        if slug == "slack":
            # Never move a token Slack has revoked (the retired EchoBot) into
            # the vault as THE bot credential; the Neo app's own tokens are
            # the source. Logged, not fatal.
            try:
                from neo.channels.slack import apps as _slack_apps
                if _slack_apps.token_verdict(tok) is False:
                    print(f"providers: skipping {env_name}: Slack rejects it "
                          "(revoked); the org's Slack app tokens are used instead",
                          file=sys.stderr)
                    continue
            except Exception:  # noqa: BLE001 - cannot check: keep old behaviour
                pass
        want_secret(app_secrets.app_secret_name(slug, cred),
                    tok, f"env {env_name}")
    return steps


def cmd_providers(args) -> int:
    _boot(args.db)
    from neo.core import org_config
    steps = provider_plan()
    if not steps:
        print("providers: nothing to move; org settings and vault already hold this install's apps")
        return 0
    for s in steps:
        print(f"{'apply' if args.apply else 'would set'}: {s['kind']} {s['name']} "
              f"(from {s['source']})")
    if not args.apply:
        print("dry run; re-run with --apply --as <super admin email>")
        return 0
    if not args.actor or "@" not in args.actor:
        print("providers --apply needs --as <super admin email> (the vault owner)", file=sys.stderr)
        return 2
    from neo.core import app_secrets
    for s in steps:
        if s["kind"] == "setting":
            org_config.set(s["name"], s["value"], by=args.actor)
        else:
            app_secrets.upsert(s["name"], s["value"], owner=args.actor)
    print(f"providers: wrote {len(steps)} item(s)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="org_seed", description=__doc__.split("\n")[0])
    ap.add_argument("--db", help="state DB path (default: the services' DB)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply", help="write a bundle into the DB")
    a.add_argument("bundle")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--as", dest="actor", default="org_seed",
                   help="who is applying (recorded as updated_by; skills need a super admin)")
    a.set_defaults(func=cmd_apply)
    v = sub.add_parser("verify", help="compare the DB with a bundle")
    v.add_argument("bundle")
    v.set_defaults(func=cmd_verify)
    e = sub.add_parser("export", help="dump the DB as a bundle")
    e.add_argument("-o", "--out")
    e.set_defaults(func=cmd_export)
    bd = sub.add_parser("bundle", help="fold seed.jsonl files into a bundle")
    bd.add_argument("seeds", nargs="+")
    bd.add_argument("-o", "--out")
    bd.set_defaults(func=cmd_bundle)
    pv = sub.add_parser("providers", help="move env/file sign-in apps into settings + vault")
    pv.add_argument("--apply", action="store_true", help="write (default: dry run)")
    pv.add_argument("--as", dest="actor", default="",
                    help="super admin email: owner of the vault secrets and updated_by")
    pv.set_defaults(func=cmd_providers)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
