#!/usr/bin/env python3
"""``neo storage`` -- what Neo keeps in temporary files, and when it cleans.

    neo storage                       every setting, its value and its source
    neo storage set <name>=<value>…   change settings, at once, no restart
    neo storage reset <name>…         back to the server config or the default
    neo storage preview               what a cleaning would delete (deletes nothing)
    neo storage clean                 delete what the preview lists
    neo storage status --json         everything the settings page shows

Names are the ones ``neo storage`` prints. Values: ``20%``, ``100 GB``, ``on``,
``off`` or a number. ``preview`` and ``clean`` take ``--only FOLDER`` to look at
one folder, and then run right here.

Inside a Neo turn this speaks as the turn's person (super admins only).
Otherwise it runs on the server, as the account Neo runs under. The same
settings can be put in the server config as ``NEO_STORAGE_<NAME>``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neo.core import paths, storage_clean as sc, storage_settings as ss  # noqa: E402


def _api(method: str, path: str, body: dict | None = None) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from neo_device import call
    code, got = call(method, "/api/org" + path, body)
    if not 200 <= code < 300:
        got = got if isinstance(got, dict) else {}
        raise SystemExit("refused: " + str(got.get("detail") or got.get("error") or code))
    return got


def _in_turn() -> bool:
    return bool((os.environ.get("NEO_TURN_TOKEN") or "").strip())


def _status() -> dict:
    return _api("GET", "/storage") if _in_turn() else sc.status()


def _change(changes: dict) -> dict:
    if _in_turn():
        return _api("PUT", "/storage", {"changes": changes})
    from neo.core.storage import Store
    if not Path(paths.state_db_path()).exists():
        raise SystemExit("refused: Neo has no database here yet. Start it once first.")
    store = Store.system(Path(paths.state_db_path()), reason="neo storage command")
    try:
        try:
            saved = store.get_storage_policy()
        except ValueError:
            saved = {}
        store.set_storage_policy(ss.with_changes(saved, changes, ss.disk()[0]))
    except ss.SettingError as e:
        raise SystemExit(f"refused: {e}") from None
    sc.settings_changed()
    return sc.status()


_FROM = {"saved": "saved", "default": "default"}


def _show(st: dict) -> None:
    for r in st["rows"]:
        src = _FROM.get(r["source"]) or f"server config ({r['source_name']})"
        print(f"{r['key']:<22}{r['text']:<28}{src:<16}{r['meaning']}")
    print()
    for line in st["explain"]:
        print(line)
    print("Always kept: " + st["kept"])
    if st["temp"]["bytes"] is not None:
        print(f"Temporary files now: about {ss.gb(st['temp']['bytes'])}.")
    if (st.get("last") or {}).get("reason"):
        print("Last cleaning: " + st["last"]["reason"])


def _list(out: dict) -> None:
    if out.get("busy"):
        raise SystemExit(out["reason"])
    for i in out.get("items", []):
        used = time.strftime("%Y-%m-%d", time.gmtime(i["touched"])) if i.get("touched") else ""
        print(f"{ss.gb(i['bytes']):>10}  {i['kind']:<14}{used:<12}{i['path']}")
    word = "Would free" if out["dry"] else "Freed"
    for kind, k in sorted(out["by_kind"].items(), key=lambda x: -x[1]["bytes"]):
        print(f"{kind}: {k['count']}, {ss.gb(k['bytes'])}")
    print(f"{word} {ss.gb(out['freed_bytes'])}. {out['reason']}".strip())
    for e in out["errors"]:
        print("could not handle " + e)


def _run(mode: str, only: str | None, as_json: bool) -> int:
    if _in_turn() and not only:
        _api("POST", "/storage/" + ("clean" if mode == "now" else "preview"))
        print("Started. `neo storage` shows the result when it is done.")
        return 0
    out = sc.run(mode, only=Path(only) if only else None)
    if as_json:
        print(json.dumps(out, indent=1))
    else:
        _list(out)
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["_work"]:                # what spawn() starts
        mode, need = argv[1], int(argv[2])
        if mode == "jobs":
            sc.job_scratch.sweep()
            return 0
        # Somebody pressed a button: a check that began a moment earlier must not win.
        out = sc.run(mode, need=need, wait=mode in ("now", "preview"))
        out.pop("items", None)
        print(json.dumps(out))
        return 0
    if argv[:1] == ["check"]:                # the scheduled minute check
        print("storage: " + (sc.tick() or "nothing to do"))
        return 0
    ap = argparse.ArgumentParser(prog="neo storage", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="op")
    for op in ("show", "status"):
        sub.add_parser(op).add_argument("--json", action="store_true")
    sub.add_parser("set").add_argument("pairs", nargs="+", metavar="name=value")
    sub.add_parser("reset").add_argument("names", nargs="+")
    for op in ("preview", "clean"):
        x = sub.add_parser(op)
        x.add_argument("--only", metavar="FOLDER")
        x.add_argument("--json", action="store_true")
    a = ap.parse_args(argv or ["show"])
    if a.op in ("show", "status"):
        st = _status()
        print(json.dumps(st, indent=1)) if a.json else _show(st)
        return 0
    if a.op == "set":
        if any("=" not in p for p in a.pairs):
            ap.error("write name=value")
        _show(_change(dict(p.split("=", 1) for p in a.pairs)))
        return 0
    if a.op == "reset":
        _show(_change({n: None for n in a.names}))
        return 0
    return _run("now" if a.op == "clean" else "preview", a.only, a.json)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
