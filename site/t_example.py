"""Store and run the page's example the way the product does, in an empty data folder.

  t_example.py <repo>     (NEO_* already point at a throwaway folder; product_facts.py does this)

The record goes through org_apps.add_app and the script through app_automations, so both get the
product's own checks. The script is then run by the product's harness. NOT proven here: the
systemd sandbox around a real run. Prints {"log": [...], "result": ...} for the page."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
repo, here = Path(sys.argv[1]).resolve(), Path(__file__).resolve().parent
from neo.domain import app_automations as store, org_apps
ME, OTHER = "sam@example.com", "kim@example.com"
org_apps._is_super = lambda e: False
org_apps._is_org_member = lambda e: e in (ME, OTHER)
org_apps._role_of = lambda e: "member"
rec = json.loads((here / "content/example/tea_rota.json").read_text())
src = (here / "content/example/tea_rota.py").read_text()
def refused(f, *a, **k):
    try: f(*a, **k)
    except ValueError: return True
    return False
org_apps.add_app(rec, created_by=ME)
assert org_apps.can_view(rec["slug"], ME) and not org_apps.can_view(rec["slug"], OTHER), "a new app is not private"
assert refused(org_apps.add_app, {**rec, "slug": "tea_two", "colour": "red"}, created_by=ME), "unknown field accepted"
assert refused(org_apps.add_app, {**rec, "slug": "Tea-Two"}, created_by=ME), "bad slug accepted"
assert refused(store.set_automation, rec["slug"], src, actor=OTHER, kind="python"), "a stranger stored a script"
for bad in ("import subprocess\n", "import socket\n"): assert refused(store.set_automation, rec["slug"], bad + src, actor=ME, kind="python"), bad
assert refused(store.set_automation, rec["slug"], "def go(app):\n    pass\n", actor=ME, kind="python"), "no run() accepted"
assert refused(store.set_automation, rec["slug"], "def run(app):\n    return open('x').read()\n", actor=ME, kind="python"), "open() accepted"
assert store.set_automation(rec["slug"], src, actor=ME, kind="python")["version"] == 1
assert store.set_automation(rec["slug"], src + "\n", actor=ME, kind="python")["version"] == 2, "a save is not a new version"
def go(params):
    d = Path(tempfile.mkdtemp(dir=os.environ["HOME"])); (d / "scratch").mkdir()
    (d / "run.json").write_text(json.dumps({"spec": rec, "params": params, "kind": "python", "files": []}))
    (d / "script.py").write_text(src)
    p = subprocess.run([sys.executable, str(repo / "neo/domain/app_harness.py")], cwd=d, capture_output=True, text=True,
                       env={**os.environ, "NEO_APP_RUN_DIR": str(d)}, timeout=60)
    assert (d / "result.json").exists(), p.stderr[-800:]
    return json.loads((d / "result.json").read_text())
out = go({"names": "Ana,Bo,Cy", "week": "7"})
assert out["ok"] and out["result"] == {"week": 7, "makes_the_tea": "Bo"}, out
assert go({"names": "Ana,Bo,Cy", "week": "8"})["result"]["makes_the_tea"] == "Cy"
assert not go({"names": "Ana", "week": "soon"})["ok"], "a bad week did not fail"
json.dump({"log": out["log"], "result": out["result"]}, sys.stdout)
