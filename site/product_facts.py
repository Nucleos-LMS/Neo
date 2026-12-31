#!/usr/bin/env python3
"""Write content/product.json: the apps, the setup steps and the example's output, as the product gives them.

  python3 site/product_facts.py            # write the file again, after a change to an app or the example
  python3 site/product_facts.py --check    # say if the file is out of date; change nothing

Run it with a Python that has Neo's packages. The file is kept in the repository so the website
itself builds with plain Python. neo/tests/test_site.py runs the check."""
import json, os, re, subprocess, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
FILE = HERE / "content/product.json"

def ask_neo(script, *args):
    """Run one of our small scripts against the code tree, in an empty data folder with an empty environment."""
    with tempfile.TemporaryDirectory() as d:
        for x in ("creds", "data"): (Path(d) / x).mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": d, "NEO_HOME": str(REPO), "NEO_DATA": f"{d}/data", "NEO_STATE_DB": f"{d}/state.db", "NEO_CREDS_DIR": f"{d}/creds",
               "ECHO_APP_RUNS": f"{d}/runs", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(REPO)}
        r = subprocess.run([sys.executable, str(HERE / script), *args], env=env, cwd=d, capture_output=True, text=True, timeout=300)
    if r.returncode: sys.exit(f"{script} failed: {r.stderr.strip()[-1200:]}")
    return json.loads(r.stdout)

def main():
    facts, ex = ask_neo("app_facts.py"), ask_neo("t_example.py", str(REPO))
    facts["example"] = "\n".join([re.sub(r"^\[[\d:]+\] ", "", x) for x in ex["log"]] + ["RESULT: " + json.dumps(ex["result"])])
    new = json.dumps(facts, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    if "--check" in sys.argv[1:]:
        if not FILE.is_file() or FILE.read_text() != new: sys.exit("site/content/product.json is out of date: run python3 site/product_facts.py")
        return
    FILE.write_text(new); print(f"wrote {FILE.name}: {len(facts['apps'])} apps, {len(facts['steps'])} with setup steps")
if __name__ == "__main__":
    main()
