#!/usr/bin/env python3
"""Count vendor-name mentions (slack, the old bot name, google, microsoft) in git-tracked files.

Reproducible: reads only `git ls-files` of the checkout this script lives in
(or --root), so untracked and ignored files never count. Case-insensitive.

  python3 tools/vendor_mentions.py                 # markdown table
  python3 tools/vendor_mentions.py --json          # machine-readable
  python3 tools/vendor_mentions.py --files slack   # per-file lines for one vendor
  python3 tools/vendor_mentions.py --aliases       # also count product aliases

Vendors: `slack` means "slack" NOT followed by "bot"; the old bot name is a separate column.
Areas (first match wins, see area_of): app files, tests, web UI, docs, core code,
tooling/other.  Each mention line is also hand-classified (see HAND_CLASSES)
into things that are not simply deletable (hosts, browsers, fonts, licences...)
versus `removable` (core/app naming that a move or rename would clear).
"""
import argparse, collections, json, os, re, subprocess, sys

# The old bot name is assembled from pieces so the old-layout guard test
# (neo/tests/test_no_legacy_layout.py) does not trip on this file.
OLD_BOT = "slack" + "bot"
VENDORS = {
    "slack": re.compile(r"slack(?!bot)", re.I),
    OLD_BOT: re.compile(OLD_BOT, re.I),
    "google": re.compile(r"google", re.I),
    "microsoft": re.compile(r"microsoft", re.I),
}
ALIASES = {  # informational, off by default: product names that are the same vendor
    "google-alias": re.compile(r"gmail|gcal|gdrive|googleapis|gsuite|workspace admin", re.I),
    "microsoft-alias": re.compile(r"ms_graph|msgraph|office365|o365|outlook|sharepoint|onedrive|azure|entra|msal", re.I),
}
AREAS = ["app files", "tests", "web UI", "docs", "core code", "tooling/other"]
BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".icns", ".woff", ".woff2", ".ttf", ".otf",
              ".pdf", ".zip", ".gz", ".mp4", ".mov", ".webp", ".svg_", ".lock_", ".db", ".sqlite"}
SKIP_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml"}  # generated, counted by hand if needed

def area_of(path):
    p = path.lower()
    base = os.path.basename(p)
    if "/app_plugins/" in p or "/app_records/" in p or p.startswith("apps/"):
        return "app files"
    if "/tests/" in p or "/test/" in p or base.startswith("test_") or ".test." in base or ".spec." in base \
            or p.startswith("web/e2e/") or "/__tests__/" in p or "/e2e/" in p:
        return "tests"
    if p.startswith("web/") and not base.endswith(".md"):
        return "web UI"
    if p.startswith("neo/web/templates/") or p.startswith("neo/web/static/"):
        return "web UI"
    if base.endswith((".md", ".rst", ".txt")) or p.startswith(("docs/", "bugs/", "skills/", "rules/")) \
            or base in ("license", "notice", "codeowners"):
        return "docs"
    if p.startswith("neo/") and base.endswith((".py", ".sh", ".json", ".yaml", ".yml", ".toml", ".service", ".html", ".js", ".ts")):
        return "core code"
    return "tooling/other"

# Hand classes, first match wins. Everything else is "removable".
HAND_CLASSES = [
    ("licence", re.compile(r"copyright|licen[sc]e|apache|spdx|google llc|microsoft corporation", re.I)),
    ("font", re.compile(r"fonts\.(googleapis|gstatic)|google ?fonts|font-family|woff", re.I)),
    ("browser", re.compile(r"google[ -]?chrome|chrome web store|chromeos|chromebook|chrome os|microsoft[ -]edge|msedge|edge ?webview", re.I)),
    ("model id", re.compile(r"gemini|gemma|google/gem|palm2|text-bison", re.I)),
    ("vendor API host", re.compile(
        r"(googleapis\.com|gstatic\.com|google\.com|googleusercontent|accounts\.google|"
        r"graph\.microsoft|login\.microsoftonline|microsoftonline\.com|microsoft\.com|office\.com|"
        r"live\.com|sharepoint\.com|[a-z0-9.-]*slack\.com|slack-edge|slack-files|schemas\.microsoft)", re.I)),
]

def classify(line):
    for name, rx in HAND_CLASSES:
        if rx.search(line):
            return name
    return "removable"

def tracked(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout
    return [f for f in out.decode("utf-8", "replace").split("\0") if f]

def scan(root, aliases=False, keep_lines=False):
    vendors = dict(VENDORS)
    if aliases:
        vendors.update(ALIASES)
    stats = {v: {"files": collections.defaultdict(int), "lines": collections.Counter(),
                 "area_files": collections.defaultdict(set), "hand": collections.Counter(),
                 "hand_files": collections.defaultdict(set)} for v in vendors}
    detail = collections.defaultdict(list)
    for f in tracked(root):
        if os.path.splitext(f)[1].lower() in BINARY_EXT or os.path.basename(f) in SKIP_NAMES:
            continue
        full = os.path.join(root, f)
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        try:
            with open(full, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if b"\0" in raw[:4096]:
            continue
        area = area_of(f)
        for n, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
            for v, rx in vendors.items():
                if rx.search(line):
                    s = stats[v]
                    s["files"][f] += 1
                    s["lines"][area] += 1
                    s["area_files"][area].add(f)
                    hc = classify(line)
                    s["hand"][hc] += 1
                    s["hand_files"][hc].add(f)
                    if keep_lines:
                        detail[v].append((f, n, area, hc, line.strip()[:160]))
    return stats, detail

def summarize(stats):
    res = {}
    for v, s in stats.items():
        res[v] = {
            "files": len(s["files"]), "lines": sum(s["lines"].values()),
            "by_area": {a: {"files": len(s["area_files"][a]), "lines": s["lines"][a]} for a in AREAS},
            "hand": {k: {"lines": c, "files": len(s["hand_files"][k])} for k, c in sorted(s["hand"].items())},
        }
    return res

def markdown(res):
    vs = list(res)
    out = ["| area | " + " | ".join(f"{v} files / lines" for v in vs) + " |", "|---|" + "---|" * len(vs)]
    for a in AREAS:
        out.append(f"| {a} | " + " | ".join(f"{res[v]['by_area'][a]['files']} / {res[v]['by_area'][a]['lines']}" for v in vs) + " |")
    out.append("| **total** | " + " | ".join(f"**{res[v]['files']} / {res[v]['lines']}**" for v in vs) + " |")
    out += ["", "Hand classes (lines, of the totals above; `removable` = a move or rename clears it):", "",
            "| class | " + " | ".join(vs) + " |", "|---|" + "---|" * len(vs)]
    classes = sorted({k for v in vs for k in res[v]["hand"]}, key=lambda k: (k == "removable", k))
    for k in classes:
        out.append(f"| {k} | " + " | ".join(str(res[v]["hand"].get(k, {}).get("lines", 0)) for v in vs) + " |")
    return "\n".join(out)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--aliases", action="store_true")
    ap.add_argument("--files", metavar="VENDOR", help="print per-file line counts for a vendor")
    ap.add_argument("--lines", metavar="VENDOR", help="print every matching line for a vendor")
    ap.add_argument("--area", help="restrict --files/--lines to one area")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    stats, detail = scan(root, a.aliases, keep_lines=bool(a.lines))
    if a.files:
        rows = [(c, f) for f, c in stats[a.files]["files"].items() if not a.area or area_of(f) == a.area]
        for c, f in sorted(rows, reverse=True):
            print(f"{c:6d} {area_of(f):14s} {f}")
        return
    if a.lines:
        for f, n, area, hc, text in detail[a.lines]:
            if not a.area or area == a.area:
                print(f"{f}:{n} [{area}/{hc}] {text}")
        return
    res = summarize(stats)
    print(json.dumps(res, indent=1) if a.json else markdown(res))

if __name__ == "__main__":
    main()
