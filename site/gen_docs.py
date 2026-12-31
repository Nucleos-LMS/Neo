#!/usr/bin/env python3
"""Add /docs/ and its pages to a built landing page. site/build.py runs this.

  python3 site/gen_docs.py --repo . --base <landing page folder> --out <new folder> [--banned FILE]

The words are in content/*.md. The commands are checked against the code tree, so
the pages cannot say something the repository does not:
  * every line of a ```bash block, and every command on the start page, must appear in SELF-HOST.md, README.md or
    setup_link.py, or be in EXTRA below with a fact that proves it;
  * <!-- fact: FILE :: REGEX --> must match FILE;
  * {{include: FILE # Heading}} copies that section of the repository's guide;
  * every link into the repository must be a file (and heading) that exists;
  * on the guide pages (GUIDES) bold means "these exact words are on the screen", so every
    **bold** text must be a label in the web app's source. A lead-in ending in ":" or "." is not one;
  * {{apps}}, {{app-steps}} and {{example-output}} come from content/product.json, which product_facts.py
    writes from the product itself. neo/tests/test_site.py fails when that file is out of date;
  * {{file: X}} shows the example;
  * ![what the picture shows](NAME.webp) Caption  is a real screen from img/docs, taken on a test Neo with made-up
    people. It needs a description and must be under 200 KB. Lines that follow each other stand side by side.
  * --banned FILE holds one regular expression per line that no page may match.
Any miss stops the build and nothing is written."""
import argparse, html, json, re, shutil, struct, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
GH = "https://github.com/Nucleos-LMS/Neo"
SITE = "https://yourneo.ai"
BANNED = [re.compile(r"[\u2014\u2013]|install-path-ok|/home/")]  # no long dashes, notes to our own checks, or personal folders
SOURCES = ("docs/SELF-HOST.md", "README.md", "neo/core/setup_link.py")
EXTRA = {
    "sudo nano /etc/neo/neo.env": ("neo/install/install.sh", r'NEO_ETC="?\$?\{?[^\n]*/etc/neo'),  # install-path-ok: documented install layout
    "sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com -- --access private":
        ("neo/install/install.sh", r"--access\) ACCESS="),
    "sudo neo-setup reset-password person@yourcompany.com": ("neo/install/neo-setup", r"reset-password\)"),
    "curl -s https://neo.example.com/healthz": ("neo/web/app.py", r'@app\.get\("/healthz"\)'),
    "curl -s http://127.0.0.1:8443/healthz": ("neo/install/install.sh", r"8443"),
    "sudo systemctl status neo-web neo-sessions": ("docs/SELF-HOST.md", r"systemctl restart neo-web neo-sessions"),
    "sudo journalctl -u neo-web -u neo-sessions -n 100": ("docs/SELF-HOST.md", r"systemctl restart neo-web neo-sessions"),
}
PAGES = (("index", "/docs/"), ("self-host", "/docs/self-host/"), ("using-neo", "/docs/using-neo/"), ("people", "/docs/people/"),
         ("apps", "/docs/apps/"), ("build-an-app", "/docs/build-an-app/"), ("safety", "/docs/safety/"), ("backup-and-help", "/docs/backup-and-help/"),
         ("privacy", "/privacy/"))   # the App Store listing names this address: do not move it
GUIDES = {n for n, _ in PAGES[2:]}
KINDS = {"oauth": "Sign in", "api_key": "API key", "browser_session": "Signed-in browser", "service_account": "Service account"}
MODES = {("personal",): "Your own", ("org",): "One for the organization"}
errors = []
def need(ok, msg):
    if not ok: errors.append(msg)
squash = lambda s: re.sub(r"\s+", " ", s).strip()
slug = lambda s: re.sub(r"[^a-z0-9 -]", "", re.sub(r"[`*]", "", s).lower()).strip().replace(" ", "-")

def unmark(s):
    """Drop the notes that mark a documented install path for the repository's own path test."""
    return re.sub(r"  # install-path-ok:[^'\n]*", "", s)

def include(repo, path, heading):
    t = (repo / path).read_text()
    m = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", t, re.S | re.M)
    if not m: need(False, f"no section {heading} in {path}"); return ""
    s = re.sub(r" *<!--.*?-->", "", m.group(1), flags=re.S)
    return unmark(s).strip()

def whole(code):
    """Keep each word of a command on one line: a browser breaks after a hyphen, which splits options like --domain."""
    # A longer word than this would run off a phone screen, so it may still break.
    return re.sub(r"\S*-\S*", lambda m: f'<span class="w">{m[0]}</span>' if len(html.unescape(m[0])) <= 34 else m[0], code)


def inline(s):
    codes = []
    s = re.sub(r"`([^`]+)`", lambda m: codes.append(m.group(1)) or f"\0{len(codes)-1}\0", s)
    s = html.escape(s, quote=False)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s, flags=re.S)
    return re.sub("\0(\\d+)\0", lambda m: f"<code>{whole(html.escape(codes[int(m.group(1))], quote=False))}</code>", s)

plain = lambda s: s.replace("\u2192", ">").replace(" \u2014 ", ", ").replace("\u2013", "-").replace("|", "/")

def webp_size(p):
    """Width and height from the file's own header, for the three kinds of webp."""
    b = p.read_bytes()[:30]
    if b[:4] != b"RIFF" or b[8:12] != b"WEBP": return 0, 0
    if b[12:16] == b"VP8X": return 1 + int.from_bytes(b[24:27], "little"), 1 + int.from_bytes(b[27:30], "little")
    if b[12:16] == b"VP8L":
        v = struct.unpack("<I", b[21:25])[0]; return 1 + (v & 0x3FFF), 1 + (v >> 14 & 0x3FFF)
    return tuple(x & 0x3FFF for x in struct.unpack("<HH", b[26:30]))

def shot(line):
    m = re.fullmatch(r"!\[(.*?)\]\(([\w-]+\.webp)\) (.+)", line); f = m and HERE / "img/docs" / m[2]
    need(m and m[1].strip(), f"a picture needs a description, a file and a caption: {line[:80]}")
    need(m and f.is_file(), f"no picture: {line[:80]}")
    if not m or not f.is_file(): return ""
    need(f.stat().st_size < 200_000, f"{m[2]} is over 200 KB")
    w, h = webp_size(f); need(w and h, f"{m[2]} is not a webp picture")
    u = f"/img/docs/{m[2]}"   # the files hold two pixels for each one shown, so they stay sharp
    return (f'<figure class="docs-shot"><a href="{u}"><img src="{u}" alt="{html.escape(m[1])}" width="{w // 2}" height="{h // 2}" '
            f'loading="lazy" decoding="async"></a><figcaption>{inline(m[3])}</figcaption></figure>')

def app_table(apps):
    rows = ["| App | What it covers | How it connects | Whose sign-in |", "| --- | --- | --- | --- |"]
    need(apps, "the product lists no apps")
    for a in sorted(apps, key=lambda a: a["name"].lower()):
        for k in a["kinds"]: need(k in KINDS, f"app {a['id']}: no words for connection kind {k!r}")
        name = re.sub(r" \(browser session\)$", "", a["name"])
        rows.append(f"| {plain(name)}{' (not yet tested)' if a['not_yet_tested'] else ''} | {plain(a['description']) or 'No description yet'} | {', '.join(KINDS.get(k, k) for k in a['kinds'])} | {MODES.get(tuple(a['modes']), 'Your own or a shared one')} |")
    return "\n".join(rows)

def app_steps(steps):
    out = []
    for s in steps:
        out.append(f"### {plain(s['name'])} {{#setup-{s['id'].replace('_', '-')}}}\n")
        out += [f"{n}. {plain(x)}".replace("{redirect_uri}", "the address the screen shows you") for n, x in enumerate(s["steps"], 1)]
        if s["console"]: out.append(f"\n[Open the {plain(s['name'])} console]({s['console']})\n")
    return "\n".join(out)

def screen_words(repo):
    """Every word the web app can show, tests left out."""
    fs = [f for f in (repo / "web/src").rglob("*.ts*") if ".test." not in f.name] + list((repo / "neo/web/templates").rglob("*.html"))
    return squash(html.unescape("\n".join(f.read_text() for f in fs)))

def render(md):
    out, toc, n = [], [], 0
    L = md.split("\n"); i = 0
    item = re.compile(r"^(- |\d+\. )")
    while i < len(L):
        s = L[i]
        if not s.strip(): i += 1; continue
        if s.startswith("```"):
            j = i + 1
            while not L[j].startswith("```"): j += 1
            n += 1; code = whole(html.escape("\n".join(L[i+1:j]), quote=False))
            out.append(f'<div class="dl-cmd"><pre><code id="cmd-{n}">{code}</code></pre><button class="copy-btn" type="button" data-copy="cmd-{n}" aria-label="Copy these lines">Copy</button></div>')
            i = j + 1; continue
        m = re.match(r"^(##+) (.*?)(?: \{#([\w-]+)\})?$", s)
        if m:
            lv, text, ident = len(m[1]), m[2], m[3] or slug(m[2])
            out.append(f'<h{lv} id="{ident}">{inline(text)}</h{lv}>')
            if lv == 2: toc.append((ident, text))
            i += 1; continue
        if s.startswith("::: "):
            j = i + 1
            while L[j] != ":::": j += 1
            body = L[i+1:j]
            if s == "::: cards":
                cs = []
                for b in body:
                    k = re.match(r"- \[(.+?)\]\((.+?)\) (.+)", b)
                    cs.append(f'<a class="docs-card" href="{k[2]}"><strong>{inline(k[1])}</strong><span>{inline(k[3])}</span></a>')
                out.append('<div class="docs-cards">' + "".join(cs) + "</div>")
            else: out.append(f'<p class="docs-note">{inline(" ".join(body))}</p>')
            i = j + 1; continue
        if s.startswith("!["):
            figs = []
            while i < len(L) and L[i].startswith("!["): figs.append(shot(L[i])); i += 1
            out.append(figs[0] if len(figs) == 1 else f'<div class="docs-shots">{"".join(figs)}</div>'); continue
        if s.startswith("| "):
            rows = []
            while i < len(L) and L[i].startswith("| "): rows.append([c.strip() for c in L[i].strip().strip("|").split(" | ")]); i += 1
            head, body = rows[0], rows[2:]
            need(all(len(r) == len(head) for r in body), f"uneven table: {head}")
            out.append("<table><thead><tr>" + "".join(f'<th scope="col">{inline(c)}</th>' for c in head) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f'<td data-h="{html.escape(h)}">{inline(c)}</td>' for h, c in zip(head, r)) + "</tr>" for r in body) + "</tbody></table>"); continue
        if item.match(s):
            tag = "ul" if s.startswith("- ") else "ol"; items = []
            while i < len(L) and (item.match(L[i]) or L[i].startswith("  ")):
                if item.match(L[i]): items.append(item.sub("", L[i], count=1))
                else: items[-1] += "\n" + L[i].strip()
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{inline(x)}</li>" for x in items) + f"</{tag}>"); continue
        j = i
        while j < len(L) and L[j].strip() and not re.match(r"^(```|##|::: |- |\| |!\[)", L[j]): j += 1
        out.append(f'<p>{inline(chr(10).join(L[i:j]))}</p>'); i = j
    return "\n      ".join(out), toc

def page(meta, body, toc, path):
    nav = ""
    if path != "/docs/":
        li = "".join(f'<li><a href="#{a}">{html.escape(b)}</a></li>' for a, b in toc)
        nav = f'<details class="docs-toc" open><summary>On this page</summary><nav aria-label="On this page"><ul>{li}</ul></nav></details>'
    e = lambda k: html.escape(meta[k])
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{e("title")}{" | Neo docs" if path.startswith("/docs/") and path != "/docs/" else ""}</title>
  <meta name="description" content="{e("description")}">
  <meta name="color-scheme" content="light dark">
  <link rel="canonical" href="{SITE}{path}">
  <meta property="og:type" content="article">
  <meta property="og:site_name" content="Neo">
  <meta property="og:url" content="{SITE}{path}">
  <meta property="og:title" content="{e("title")}">
  <meta property="og:description" content="{e("description")}">
  <meta property="og:image" content="{SITE}/img/share-orchestration.png">
  <link rel="icon" href="/icons/neo-robot.png">
  <link rel="stylesheet" href="/styles.css">
  <script src="/landing.js" defer></script>
</head>
<body class="docs-page{" docs-index" if path == "/docs/" else ""}">
  <div class="page-aurora" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span><span></span></div>
  <nav class="nav" aria-label="Main">
    <a class="nav-brand" href="/"><img src="/icons/neo-robot.png" alt="" class="nav-logo"><span>Neo</span></a>
    <div class="nav-links">
      <a href="/docs/">Docs</a>
      <a href="/docs/self-host/">Set up your own server</a>
      <a href="/#download">Download</a>
    </div>
    <div class="nav-cta"><a class="btn btn-primary" href="{GH}">Get the code</a></div>
  </nav>
  <header class="docs-hero">
    <p class="eyebrow">{e("eyebrow")}</p>
    <h1>{meta["heading"]}</h1>
    <p class="lede">{e("lede")}</p>
  </header>
  <div class="docs-wrap{" with-toc" if nav else ""}">
    {nav}
    <main class="docs-body">
      {body}
    </main>
  </div>
  <footer class="footer">
    <div class="footer-brand"><img src="/icons/neo-robot.png" alt="" class="nav-logo">
      <span>Neo, made by <a class="text-link" href="https://www.nucleos.com">Nucleos</a></span></div>
    <div class="footer-links">
      <a href="/">Home</a>
      <a href="/docs/">Docs</a>
      <a href="/docs/self-host/">Set up your own server</a>
      <a href="{GH}">GitHub</a>
      <a href="/privacy/">Privacy</a>
      <a href="{GH}/blob/main/LICENSE">License</a>
    </div>
  </footer>
</body>
</html>
'''

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--base", type=Path, required=True); ap.add_argument("--out", type=Path, required=True); ap.add_argument("--banned", type=Path)
    a = ap.parse_args(); repo = a.repo
    if a.out.exists(): sys.exit(f"{a.out} already exists; nothing changed")
    corpus = squash(html.unescape(" ".join((repo / s).read_text() for s in SOURCES)))
    pages, facts, cmds, labels = {}, 0, 0, 0
    product, screen = json.loads((HERE / "content/product.json").read_text()), screen_words(repo)
    for name, path in PAGES:
        _, fm, md = unmark((HERE / f"content/{name}.md").read_text()).split("---\n", 2)
        meta = dict(l.split(": ", 1) for l in fm.strip().split("\n"))
        md = md.replace("{GH}", GH)
        for f, rx in re.findall(r"<!-- fact: (\S+) :: (.+?) -->", md):
            facts += 1; need((repo / f).is_file() and re.search(rx, (repo / f).read_text()), f"fact not in {f}: {rx}")
        md = re.sub(r"<!--.*?-->\n?", "", md, flags=re.S)
        for block in re.findall(r"^```bash\n(.*?)^```", md, re.S | re.M):
            for line in re.sub(r"\\\n\s*", "", block).strip().split("\n"):
                cmds += 1; q = squash(line)
                if q in EXTRA:
                    f, rx = EXTRA[q]; need(re.search(rx, (repo / f).read_text()), f"proof gone for: {q}")
                else: need(q in corpus or q in squash(corpus.replace("\\ ", "")), f"command not in the repository: {q}")
        if name in GUIDES:
            for w in re.findall(r"\*\*(.+?)\*\*", re.sub(r"^```.*?^```", "", md, flags=re.S | re.M), re.S):
                if w.rstrip()[-1] in ":.": continue  # a lead-in ("**Tasks:** ..."), not a button
                labels += 1; q = re.escape(squash(w))
                need(re.search(rf"""[>'"`}}] ?{q} ?[<'"`{{\u2026]""", screen), f"{path}: not a label on the screen: {w}")
        for k, v in (("{{apps}}", app_table(product["apps"])), ("{{app-steps}}", app_steps(product["steps"])), ("{{example-output}}", product["example"])):
            md = md.replace(k, v)
        md = re.sub(r"\{\{file: (\S+)\}\}", lambda m: (HERE / "content" / m[1]).read_text().strip(), md)
        md = re.sub(r"\{\{include: (\S+) # (.+?)\}\}", lambda m: include(repo, m[1], m[2]), md)
        body, toc = render(md); pages[path] = page(meta, body, toc, path)
    pages["/"] = (a.base / "index.html").read_text()
    for block in re.findall(r"<pre><code[^>]*>(.*?)</code></pre>", pages["/"], re.S):
        for line in html.unescape(block).strip().split("\n"):
            cmds += 1; need(squash(line) in corpus, f"start page: command not in the repository: {line}")
    banned = BANNED + [re.compile(x) for x in (a.banned.read_text().splitlines() if a.banned else []) if x.strip()]
    ids = {p: set(re.findall(r'\bid="([^"]+)"', h)) for p, h in pages.items()}
    for p, h in pages.items():
        for m in (m for rx in banned for m in rx.finditer(h)): need(False, f"{p}: banned text {h[max(0,m.start()-40):m.end()+20]!r}")
        need(len(re.findall(r'\bid="', h)) == len(ids[p]), f"{p}: duplicate id")
        for u in re.findall(r'href="([^"]+)"', h):
            u = html.unescape(u)
            if u.startswith(GH + "/blob/main/"):
                f, _, frag = u[len(GH + "/blob/main/"):].partition("#"); ok = (repo / f).is_file()
                need(ok, f"{p}: {u} is not in the repository")
                if ok and frag: need(frag in {slug(x) for x in re.findall(r"^#+ (.+)$", (repo / f).read_text(), re.M)}, f"{p}: no heading {frag} in {f}")
            elif u.startswith(("/", "#")):
                q, _, frag = u.partition("#"); q = q or p
                if q in pages: need(not frag or frag in ids[q] , f"{p}: dead link {u}")
                else: need((a.base / q.lstrip("/")).is_file(), f"{p}: dead link {u}")
    if errors: sys.exit("STOPPED, nothing written:\n  " + "\n  ".join(errors))
    shutil.copytree(a.base, a.out)
    for p, h in pages.items():
        d = a.out / p.strip("/"); d.mkdir(parents=True, exist_ok=True); (d / "index.html").write_text(h)
    print(f"built {len(pages)} pages; {cmds} command lines, {facts} facts and {labels} screen labels match {repo.name}")
if __name__ == "__main__":
    main()
