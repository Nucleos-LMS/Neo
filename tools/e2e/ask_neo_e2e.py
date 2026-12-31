"""Browser e2e for Ask Neo: a REAL built SPA bundle against the
LIVE backend, signed in as the turn's requester via loopback turn-token auth.

Run from inside a turn (needs NEO_TURN_TOKEN):
  $NEO_HOME/.venv/bin/python tools/e2e/ask_neo_e2e.py [slug] [outdir]
NEO_SPA_DIST=<dist> tests a candidate build before it ships (default: the
published SPA, paths.web_root()). Exit 0 = every check passed.

It caught /api/api/... on the shipped button that every unit
test missed because they spy on the API wrapper.
Static /app/* is served from the dist dir; /api/* is proxied to 127.0.0.1:$VULCAN_PORT
with X-Neo-Turn-Token. No cookie, no secret read."""
import json, mimetypes, os, sys, time
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from neo.core import paths  # noqa: E402

DIST = Path(os.environ.get("NEO_SPA_DIST") or paths.web_root())
PORT = os.environ.get("VULCAN_PORT", "8443")
TOK = os.environ["NEO_TURN_TOKEN"]
SLUG = sys.argv[1] if len(sys.argv) > 1 else "sample_app"
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "e2e/out"); OUT.mkdir(parents=True, exist_ok=True)
# This deployment's public origin (same env the web app reads); never a literal
# host, so the script ships to every install unchanged.
ORIGIN = (os.environ.get("NEO_E2E_ORIGIN") or os.environ.get("VULCAN_PUBLIC_URL") or "").rstrip("/")
if not ORIGIN:
    sys.exit("set NEO_E2E_ORIGIN (or VULCAN_PUBLIC_URL) to this Neo's public https origin")
HOST = urlparse(ORIGIN).netloc
results, errors, api_log = [], [], []

def check(name, ok, detail=""):
    results.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""), flush=True)

def handle(route):
    try:
        return _handle(route)
    except Exception:  # in-flight request when the browser closes
        pass

def _handle(route):
    req = route.request; u = urlparse(req.url)
    if u.path.startswith("/api/") or u.path.startswith("/healthz"):
        h = {k: v for k, v in req.headers.items() if k.lower() not in ("cookie", "host")}
        h["X-Neo-Turn-Token"] = TOK; h["Host"] = HOST
        r = route.fetch(url=f"http://127.0.0.1:{PORT}{u.path}" + (f"?{u.query}" if u.query else ""), headers=h)
        api_log.append((req.method, u.path, r.status))
        return route.fulfill(response=r)
    if u.path.startswith("/app"):
        rel = u.path[len("/app"):].lstrip("/")
        f = DIST / rel
        if not rel or not f.is_file():
            f = DIST / "index.html"
        ct = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
        return route.fulfill(status=200, body=f.read_bytes(), headers={"content-type": ct, "cache-control": "no-store"})
    return route.continue_()

def run(viewport, tag):
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport=viewport, service_workers="block")
        ctx.route(f"{ORIGIN}/**", handle)
        ctx.add_init_script("try{localStorage.setItem('echo:onboarding-tour:v1','done')}catch(e){}")
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"[{tag}] pageerror {e}"))
        page.on("console", lambda m: m.type == "error" and errors.append(f"[{tag}] console {m.text[:200]}"))
        page.goto(f"{ORIGIN}/app/apps/{SLUG}", wait_until="domcontentloaded")
        btn = page.get_by_role("button", name=lambda n: n.startswith("Ask Neo about")) if False else page.locator('button[aria-label^="Ask Neo about"]').first
        btn.wait_for(timeout=30000)
        check(f"{tag}: Ask Neo button in app top bar", btn.is_visible())
        frame_ok = page.locator("iframe").first
        frame_ok.wait_for(timeout=30000)
        check(f"{tag}: app iframe loads", frame_ok.get_attribute("src") or "", frame_ok.get_attribute("src"))
        page.screenshot(path=str(OUT / f"{tag}-1-app.png"))
        btn.click()
        close = page.locator('button[aria-label="Close Ask Neo"]')
        close.wait_for(timeout=30000)
        panel_title = page.get_by_text("Ask Neo ·").first
        panel_title.wait_for(timeout=30000)
        check(f"{tag}: panel opens with app thread", panel_title.is_visible(), panel_title.inner_text())
        page.wait_for_timeout(2500)
        check(f"{tag}: app still on screen with the panel", page.locator("iframe").first.is_visible())
        page.screenshot(path=str(OUT / f"{tag}-2-panel.png"))
        asks = [a for a in api_log if a[1].endswith(f"/apps/{SLUG}/ask")]
        check(f"{tag}: POST /ask returned 200", asks and all(s == 200 for *_, s in asks), asks)
        # desktop: the top-bar toggle; phone: the sheet covers the bar, so its own Close
        (close if tag == 'desktop' else page.locator('button[aria-label="Close"]').last).click(); page.wait_for_timeout(800)
        check(f"{tag}: panel closes", page.locator('button[aria-label="Close Ask Neo"]').count() == 0)
        b.close()


def home_card():
    """Home dashboard: every app card carries a ✨ Ask Neo button that opens the SAME thread."""
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
        ctx.add_init_script("try{localStorage.setItem('echo:onboarding-tour:v1','done')}catch(e){}")
        ctx.route(f"{ORIGIN}/**", handle)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"[home] pageerror {e}"))
        page.goto(f"{ORIGIN}/app/", wait_until="domcontentloaded")
        page.wait_for_timeout(6000)
        btns = page.locator('[data-testid="app-card-ask-neo"]')
        n = btns.count()
        if n == 0:
            print("SKIP home: no app cards pinned on this account's Home", flush=True)
            b.close(); return
        target = page.locator(f'[data-testid="app-card-ask-neo"][aria-label="Ask Neo about {DISPLAY}"]') if DISPLAY else btns
        (target if target.count() else btns).first.click()
        t = page.get_by_text("Ask Neo").first
        page.wait_for_timeout(4000)
        asks = [a for a in api_log if a[0] == "POST" and a[1].endswith("/ask")]
        check("home: card Ask Neo button posts /ask 200", asks and asks[-1][2] == 200, asks[-1:])
        page.screenshot(path=str(OUT / "home-ask.png"))
        b.close()

DISPLAY = None
run({"width": 1440, "height": 900}, "desktop")
run({"width": 390, "height": 844}, "mobile")
home_card()

# Same thread both times (idempotent per viewer)
import urllib.request
def ask():
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/org/apps/{SLUG}/ask", method="POST",
                               headers={"X-Neo-Turn-Token": TOK, "Host": HOST})
    return json.load(urllib.request.urlopen(r))
a1, a2 = ask(), ask()
check("same thread on repeat (no duplicate)", a1["task_number"] == a2["task_number"] and not a2["created"],
      f"task {a1['task_number']}")
check("no JS errors", not errors, errors[:5])
(OUT / "results.json").write_text(json.dumps({"slug": SLUG, "results": results, "errors": errors,
                                               "thread": a1["task_number"]}, indent=1))
sys.exit(0 if all(r["ok"] for r in results) else 1)
