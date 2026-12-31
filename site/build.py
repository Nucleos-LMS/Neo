#!/usr/bin/env python3
"""Build the public website (yourneo.ai) into a folder a web server can publish.

  python3 site/build.py --out DIR      # DIR must not exist yet, or be an earlier build

Pictures, fonts and the main styles come from neo/web/static, so they are not
kept twice. The docs pages are made by gen_docs.py from content/ and
docs/SELF-HOST.md, and checked against the code. Needs Python 3 only.

GitHub Pages cannot send response headers, so the content policy is written into
every page. It allows no inline script or style and nothing from another host."""
import argparse
import html
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STATIC = REPO / "neo/web/static"
LANDING = STATIC / "echo-landing"
MARK = ".neo-site-build"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "font-src 'self'; base-uri 'none'; form-action 'none'")
META = (f'  <meta http-equiv="Content-Security-Policy" content="{CSP}">\n'
        '  <meta name="referrer" content="strict-origin-when-cross-origin">\n')


def landing(out: Path) -> None:
    """The start page, the 404 page and every file they use."""
    for d in ("icons", "shots", "img", "fonts"):
        (out / d).mkdir(parents=True)
    pages = [(HERE / n).read_text() for n in ("index.html", "404.html")]
    for name, text in zip(("index.html", "404.html"), pages):
        (out / name).write_text(text)
    for name in set(re.findall(r'src="/?icons/([\w.-]+)"', "".join(pages))):
        shutil.copyfile(STATIC / "icons" / name, out / "icons" / name)
    for name in set(re.findall(r'src="shots/([\w.-]+)"', pages[0])):
        shutil.copyfile(LANDING / "shots/feature" / name, out / "shots" / name)
    css = "".join(p.read_text() for p in (LANDING / "styles.css", HERE / "extra.css", HERE / "docs.css"))
    css = re.sub(r"/\*.*?\*/\n?", "", css, flags=re.S)
    for name in set(re.findall(r"url\('((?:img|fonts)/[^']+)'\)", css)):
        shutil.copyfile(LANDING / name, out / name)
    (out / "styles.css").write_text(css)
    shutil.copyfile(LANDING / "landing.js", out / "landing.js")
    for name in ("share-own-layer.png", "share.png"):  # share.png: older link previews still ask for it
        shutil.copyfile(HERE / "img" / name, out / "img" / name)
    shutil.copytree(HERE / "img/docs", out / "img/docs")
    shutil.copyfile(HERE / "robots.txt", out / "robots.txt")


def finish(out: Path) -> None:
    """Add the content policy and refuse anything it would block or that is missing."""
    for f in sorted(out.rglob("*.html")):
        t, name = f.read_text(), f.relative_to(out)
        if re.search(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\bsrc=)", t):
            sys.exit(f"{name}: inline style or script, the content policy would block it")
        for u in re.findall(r'(?:\bsrc|<link rel="(?:icon|stylesheet)" href)="([^"]+)"', t):
            u = html.unescape(u)
            target = out / u.lstrip("/") if u.startswith("/") else f.parent / u
            if not target.is_file():
                sys.exit(f"{name}: {u} is missing")
        t, n = re.subn(r'(<meta charset="[^"]+">\n)', lambda m: m[1] + META, t, count=1, flags=re.I)
        if n != 1:
            sys.exit(f"{name}: no charset line to put the content policy after")
        f.write_text(t)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--banned", type=Path, help="one regular expression per line that no page may match")
    a = ap.parse_args()
    if a.out.exists() and any(a.out.iterdir()) and not (a.out / MARK).is_file():
        sys.exit(f"{a.out} is not empty and was not made by this script; nothing changed")
    with tempfile.TemporaryDirectory() as tmp:
        base, out = Path(tmp) / "base", Path(tmp) / "site"
        landing(base)
        cmd = [sys.executable, str(HERE / "gen_docs.py"), "--repo", str(REPO), "--base", str(base), "--out", str(out)]
        if a.banned:
            cmd += ["--banned", str(a.banned.resolve())]
        if subprocess.run(cmd).returncode:
            sys.exit(1)
        finish(out)
        (out / MARK).write_text("")
        if a.out.exists():
            shutil.rmtree(a.out)
        shutil.copytree(out, a.out)
    size = sum(f.stat().st_size for f in a.out.rglob("*") if f.is_file())
    print(f"{a.out}: {size:,} bytes")


if __name__ == "__main__":
    main()
