"""deploy/nginx templates + tools/neo_nginx.py (workstream W4, neo domain).

The routing contract that matters for a host move is pinned here on the
RENDERED text, so a template edit that, say, starts redirecting POSTs to the
old host's webhook URL fails before it reaches a box:

* LEGACY host: only browser page loads (GET/HEAD of /, /app/..., /t/...)
  301 to the new host; APIs, OAuth callbacks, webhooks, WebSockets, the
  desktop bridge, /healthz and old email links keep being served.
* FEED host: /api/neo/feed/v1/ only, rate-limited, 404 for everything else.
* APPS: one wildcard vhost for *.<apps_base_domain>.
* No hostname literal anywhere in the templates or the tool.

When an nginx binary is on PATH the rendered region is also run through
``nginx -t`` on unprivileged ports with a throwaway self-signed cert.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TOOL = REPO / "tools" / "neo_nginx.py"
TEMPLATES = REPO / "deploy" / "nginx"


def _load():
    spec = importlib.util.spec_from_file_location("neo_nginx_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nn = _load()

INPUTS = {
    "public_base_url": "https://neo.example.com",
    "apps_base_domain": "apps.neo.example.com",
    "feed_host": "updates.neo.example.com",
    "legacy_hosts": ["old.example.com"],
}
UPSTREAM = "127.0.0.1:8443"


def _servers(text: str) -> list[str]:
    """Top-level `server { ... }` blocks of the rendered region."""
    out, i = [], 0
    while True:
        m = re.search(r"^server\s*\{", text[i:], re.M)
        if not m:
            return out
        start = i + m.start()
        depth, j = 0, i + m.end() - 1
        while j < len(text):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        out.append(text[start:j + 1])
        i = j + 1


def _block(text: str, name: str, tls: bool = True) -> str:
    for s in _servers(text):
        if re.search(rf"server_name\s+{re.escape(name)};", s) and (("ssl" in s) == tls):
            return s
    raise AssertionError(f"no {'443' if tls else '80'} server for {name}")


def _location(server: str, head: str) -> str:
    m = re.search(rf"location {re.escape(head.strip())}\s*\{{", server)
    assert m, f"no `location {head}`"
    i = m.start()
    depth, j = 0, server.index("{", i)
    k = j
    while True:
        if server[k] == "{":
            depth += 1
        elif server[k] == "}":
            depth -= 1
            if depth == 0:
                return server[i:k + 1]
        k += 1


@pytest.fixture(scope="module")
def region() -> str:
    # pinned: the default upstream follows THIS box's units table (neo_web
    # once the cutover upstream is installed), which the asserts must not.
    return nn.render(INPUTS, upstream=UPSTREAM)


# --------------------------------------------------------------- legacy host

_STATIC = r"~ ^/static/.*(\.html?|/)$"

def test_legacy_redirects_only_page_loads(region):
    leg = _block(region, "old.example.com")
    target = "return 301 https://neo.example.com$request_uri;"
    for head in ("= /", "/app/", "/t/"):
        loc = _location(leg, head)
        assert "if ($neo_page_method)" in loc and target in loc, head
        # anything that is not a GET/HEAD falls through to being served
        assert "proxy_pass" in loc or "root " in loc or "alias " in loc, head
    assert "map $request_method $neo_page_method" in region
    m = re.search(r"map \$request_method \$neo_page_method \{(.*?)\}", region, re.S)
    assert set(re.findall(r"^\s*(\w+)\s+1;", m.group(1), re.M)) == {"GET", "HEAD"}
    assert re.search(r"default\s+0;", m.group(1))


def test_legacy_keeps_serving_apis_webhooks_bridge(region):
    leg = _block(region, "old.example.com")
    catch_all = _location(leg, "/")
    # the catch-all is a plain proxy with WebSocket upgrade — never a redirect
    assert "return 301" not in catch_all
    assert "proxy_pass http://127.0.0.1:8443" in catch_all
    assert "Upgrade $http_upgrade" in catch_all
    # nothing else on the legacy host redirects except the three page roots
    heads = re.findall(r"location\s+([^{]+?)\s*\{", leg)
    redirecting = [h for h in heads
                   if "return 301" in _location(leg, h.strip() + " ")]
    assert sorted(h.strip() for h in redirecting) == sorted(["= /", "= /app", "/app/", "/t/", _STATIC])
    # cached SPA assets stay servable so an open tab can finish loading
    assert "location /app/assets/" in leg


def test_legacy_http_only_upgrades_scheme(region):
    plain = _block(region, "old.example.com", tls=False)
    assert "return 301 https://$host$request_uri;" in plain
    assert "neo.example.com" not in plain


# ----------------------------------------------------------------- feed host

def test_feed_serves_only_the_feed_rate_limited(region):
    feed = _block(region, "updates.neo.example.com")
    loc = _location(feed, "^~ /api/neo/feed/v1/")
    assert "limit_req zone=neo_feed" in loc
    assert "proxy_pass http://127.0.0.1:8443" in loc
    assert re.search(r"location / \{\s*return 404;", feed)
    heads = [h.strip() for h in re.findall(r"location\s+([^{]+?)\s*\{", feed)]
    assert sorted(heads) == sorted([
        "/", "^~ /api/neo/feed/v1/", "= /api/neo/feed/v1/redeem",
        "= /api/neo/feed/v1/redeem-email", "= /install.sh", "= /install.sh.sig", "= /install.sh.sha256",
        "= /install-open.sh", "= /install-open.sh.sig", "= /install-open.sh.sha256"])
    assert "limit_req_zone $binary_remote_addr zone=neo_feed" in region
    assert "/app" not in feed and "Upgrade" not in feed


def test_feed_serves_the_installer_by_exact_name_only(region):
    """Only the three bootstrap files, exact-match, read-only, rate limited —
    never a prefix that would let /install.sh.anything reach the app."""
    feed = _block(region, "updates.neo.example.com")
    for name in ("/install.sh", "/install.sh.sig", "/install.sh.sha256",
                 "/install-open.sh", "/install-open.sh.sig", "/install-open.sh.sha256"):
        loc = _location(feed, f"= {name}")
        assert "limit_req zone=neo_feed " in loc, name
        assert "limit_except GET HEAD { deny all; }" in loc, name
        assert "proxy_pass http://127.0.0.1:8443" in loc, name
    assert not re.search(r"location\s+(\^~|~\*?)?\s*/install", feed)
    # port 80 never serves the installer, not even as a redirect target body
    plain = _block(region, "updates.neo.example.com", tls=False)
    assert "install.sh" not in plain


@pytest.mark.parametrize("path", ["/api/neo/feed/v1/redeem", "/api/neo/feed/v1/redeem-email"])
def test_feed_redeem_has_its_own_tight_limit(region, path):
    feed = _block(region, "updates.neo.example.com")
    loc = _location(feed, "= " + path)
    assert "limit_req zone=neo_feed_redeem " in loc
    assert "limit_except POST { deny all; }" in loc
    m = re.search(r"limit_req_zone \$binary_remote_addr zone=neo_feed_redeem:\S+ rate=(\d+)r/m;",
                  region)
    assert m and int(m.group(1)) <= 10
    # the app keys its own limiter on the real IP: nginx must pass it on
    assert "X-Forwarded-For $proxy_add_x_forwarded_for" in loc


def test_feed_tls_hardening(region):
    feed = _block(region, "updates.neo.example.com")
    assert re.search(r'Strict-Transport-Security "max-age=(\d+)', feed)
    assert int(re.search(r"max-age=(\d+)", feed).group(1)) >= 31536000
    # TLS 1.2+ comes from the certbot include (it sets ssl_protocols TLSv1.2 TLSv1.3);
    # a second ssl_protocols in the block would be a duplicate-directive error.
    assert "include /etc/letsencrypt/options-ssl-nginx.conf;" in feed
    assert not re.search(r"ssl_protocols[^;]*(SSLv|TLSv1(\.[01])?[ ;])", region)


def test_feed_http_never_serves_app_routes(region):
    plain = _block(region, "updates.neo.example.com", tls=False)
    assert "proxy_pass" not in plain
    assert re.search(r"location / \{\s*return 404;", plain)


# ---------------------------------------------------------- primary + apps

def test_primary_serves_spa_api_and_websocket(region):
    pri = _block(region, "neo.example.com")
    assert "return 301" not in _location(pri, "/")
    assert "Upgrade $http_upgrade" in pri
    app = _location(pri, "/app/ ")
    assert "frame-src https://*.apps.neo.example.com;" in app
    assert "frame-ancestors 'self'" in app
    assert "ssl_certificate /etc/letsencrypt/live/neo.example.com/fullchain.pem;" in pri


def test_apps_wildcard_vhost(region):
    m = re.search(r"server_name (~\^\(\?<app>\[a-z0-9-\]\+\)\\\.(\S+)\$);", region)
    assert m, "no wildcard apps server_name"
    assert m.group(2) == r"apps\.neo\.example\.com"
    pat = re.compile(m.group(1)[1:].replace("(?<", "(?P<"))  # PCRE -> Python
    assert pat.match("my-app.apps.neo.example.com").group("app") == "my-app"
    assert not pat.match("my-app.apps.neo.example.com.evil.org")
    assert not pat.match("a.b.apps.neo.example.com")


def test_optional_hosts_omitted_when_unset():
    r = nn.render({"public_base_url": "https://neo.example.com"})
    names = re.findall(r"server_name\s+([^;]+);", r)
    assert set(names) == {"neo.example.com"}
    assert "frame-src" not in r


# ----------------------------------------------------------- validation

@pytest.mark.parametrize("inputs,msg", [
    ({}, "public_base_url is not set"),
    ({"public_base_url": "http://neo.example.com"}, "https"),
    ({"public_base_url": "https://neo.example.com;evil"}, "not a hostname"),
    ({"public_base_url": "https://neo.example.com",
      "feed_host": "x.apps.neo.example.com",
      "apps_base_domain": "apps.neo.example.com"}, "inside the apps wildcard"),
    ({"public_base_url": "https://neo.example.com",
      "feed_host": "neo.example.com"}, "must differ"),
    ({"public_base_url": "https://neo.example.com", "feed_host": "a.example.com",
      "legacy_hosts": ["a.example.com"]}, "both the feed host"),
])
def test_render_refuses_bad_inputs(inputs, msg):
    with pytest.raises(nn.RenderError, match=re.escape(msg) if msg != "https" else "https"):
        nn.render(inputs)


def test_legacy_equal_to_public_host_is_dropped():
    r = nn.render({"public_base_url": "https://neo.example.com",
                   "legacy_hosts": ["neo.example.com", "OLD.example.com."]})
    assert "server_name old.example.com;" in r
    assert len(re.findall(r"server_name neo\.example\.com;", r)) == 2  # 443 + 80


def test_cert_lineages_overridable(region):
    r = nn.render(INPUTS, cert_names={"old.example.com": "legacy-lineage"},
                  cert_root="/certs")
    assert "/certs/legacy-lineage/fullchain.pem" in _block(r, "old.example.com")
    assert "/certs/neo.example.com/privkey.pem" in _block(r, "updates.neo.example.com")
    apps = [b for b in _servers(r) if "apps\\.neo" in b and "ssl" in b][0]
    assert "/certs/apps.neo.example.com/fullchain.pem" in apps


# ----------------------------------------------------------------- splice

def test_splice_replaces_only_its_region():
    head = "client_max_body_size 100m;\n\nserver { listen 80; }\n"
    tail = "# >>> ECHO SERVICE APPS\nserver { listen 81; }\n# <<< ECHO SERVICE APPS\n"
    first = nn.splice(head + "\n" + tail, nn.render(INPUTS))
    assert first.startswith(head) and tail in first
    again = nn.splice(first, nn.render({"public_base_url": "https://neo.example.com"}))
    assert again.startswith(head) and tail in again
    assert again.count(nn.REGION_BEGIN) == 1 and "old.example.com" not in again
    assert nn.splice(again, nn.render(INPUTS)) == first


def test_splice_refuses_unterminated_region():
    with pytest.raises(nn.RenderError):
        nn.splice(nn.REGION_BEGIN + "\nserver {}\n", nn.render(INPUTS))


def test_cli_render_and_exit_code(capsys):
    assert nn.main(["render", "--public-base", "https://neo.example.com",
                    "--apps-domain", "", "--feed-host", "", "--legacy-hosts", ""]) == 0
    assert "server_name neo.example.com;" in capsys.readouterr().out
    assert nn.main(["render", "--public-base", "http://x.example.com",
                    "--apps-domain", "", "--feed-host", "", "--legacy-hosts", ""]) == 2


# ------------------------------------------------------- no org literals

def test_no_hostname_literal_in_templates_or_tool():
    texts = {p.name: p.read_text() for p in TEMPLATES.glob("*.tmpl")}
    texts["neo_nginx.py"] = TOOL.read_text()
    assert len(texts) >= 6
    for name, text in texts.items():
        for host in re.findall(r"\b(?:[a-z0-9-]+\.)+(?:com|org|net|io)\b", text):
            # unpkg.com: the public CDN the live CSP already allows (not org data)
            assert host.endswith(("example.org", "example.com", "unpkg.com")), (name, host)
        assert "nucleos" not in text.lower(), name


# --------------------------------------------------------------- nginx -t

def test_rendered_region_passes_nginx_t(tmp_path):
    ngx = shutil.which("nginx") or ("/usr/sbin/nginx" if Path("/usr/sbin/nginx").exists() else None)
    openssl = shutil.which("openssl")
    if not ngx or not openssl:
        pytest.skip("nginx/openssl not installed")
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=test", "-keyout", str(tmp_path / "privkey.pem"),
                    "-out", str(tmp_path / "fullchain.pem")],
                   check=True, capture_output=True)
    live = tmp_path / "live"
    for lineage in ("neo.example.com", "apps.neo.example.com", "old.example.com"):
        (live / lineage).mkdir(parents=True)
        for f in ("privkey.pem", "fullchain.pem"):
            shutil.copy(tmp_path / f, live / lineage / f)
    region = nn.render(INPUTS, cert_root=str(live), tls_includes=(), spa_root=str(tmp_path),
                       upstream=UPSTREAM)
    region = re.sub(r"listen (\[::\]:)?443", lambda m: f"listen {m.group(1) or ''}18443", region)
    region = re.sub(r"listen (\[::\]:)?80\b", lambda m: f"listen {m.group(1) or ''}18080", region)
    (tmp_path / "region.conf").write_text(region)
    t = tmp_path
    (t / "nginx.conf").write_text(
        f"pid {t}/nginx.pid; error_log {t}/err.log; events {{}}\n"
        f"http {{ access_log off; client_body_temp_path {t}; proxy_temp_path {t};"
        f" fastcgi_temp_path {t}; uwsgi_temp_path {t}; scgi_temp_path {t};\n"
        f"include {t}/region.conf;\n}}\n")
    res = subprocess.run([ngx, "-t", "-c", str(t / "nginx.conf"), "-p", str(t),
                          "-e", str(t / "err.log")], capture_output=True, text=True)
    if "Permission denied" in res.stderr and "syntax is ok" in res.stderr:
        pytest.skip("nginx -t could not bind in this sandbox (syntax ok)")
    assert res.returncode == 0, res.stderr


# ------------------------------------------- splice guard: hosts served outside
# prod had a hand-made public-host vhost and the apps wildcard
# OUTSIDE the region; a plain splice rendered a second copy of each.

_HAND_MADE = """\
server {
    server_name ~^(?<app>[a-z0-9-]+)\\.apps\\.neo\\.example\\.com$;
    location / { proxy_pass http://127.0.0.1:8443; }
    listen 443 ssl;
}
server {
    listen 80;
    server_name ~^(?<app>[a-z0-9-]+)\\.apps\\.neo\\.example\\.com$;
    return 301 https://$host$request_uri;
}
server {
    server_name exact-app.apps.neo.example.com;
    listen 443 ssl;
}
"""
_HAND_MADE_PRIMARY = """\
# hand-made, the live one
server {
    server_name neo.example.com;
    location / { proxy_pass http://127.0.0.1:8443; }
    listen 443 ssl;
}
server {
    listen 80;
    server_name neo.example.com;
    return 301 https://$host$request_uri;
}
"""


def _server_names(text: str) -> list[tuple[str, bool]]:
    """(server_name token, is_tls) for every top-level server block."""
    out = []
    for s in _servers(text):
        body = re.sub(r"#[^\n]*", "", s)
        tls = "ssl" in body
        for m in re.finditer(r"server_name\s+([^;]+);", body):
            out += [(tok, tls) for tok in m.group(1).split()]
    return out


def _prod_like() -> str:
    stale_region = nn.render({"public_base_url": "https://neo.example.com",
                              "feed_host": "updates.neo.example.com",
                              "apps_base_domain": "apps.neo.example.com"},
                             skip={"host": "x", "apps": "x"})
    return _HAND_MADE + stale_region + "\n" + _HAND_MADE_PRIMARY


def test_guard_finds_out_of_region_primary_and_apps_wildcard():
    conf = _prod_like()
    skip = nn.outside_conflicts(conf, INPUTS)
    assert set(skip) == {"host", "apps"}
    primary_line = conf.splitlines().index("    server_name neo.example.com;") + 1
    assert skip["host"].endswith(f"at line {primary_line})")
    assert skip["apps"].endswith("at line 2)")


def test_splice_with_guard_emits_no_duplicate_server_name():
    conf = _prod_like()
    out = nn.splice(conf, nn.render(INPUTS, skip=nn.outside_conflicts(conf, INPUTS)))
    names = _server_names(out)
    dupes = {n for n in names if names.count(n) > 1}
    assert not dupes, dupes
    # the hosts the region still owns are rendered
    assert ("updates.neo.example.com", True) in names
    assert ("old.example.com", True) in names
    assert "# NOT RENDERED (host): neo.example.com is already served" in out
    assert out.count(nn.REGION_BEGIN) == 1
    # every byte outside the region is untouched
    assert out.startswith(_HAND_MADE) and out.endswith(_HAND_MADE_PRIMARY)
    # and without the guard the same splice WOULD duplicate (the test has teeth)
    unguarded = _server_names(nn.splice(conf, nn.render(INPUTS)))
    assert {n for n in unguarded if unguarded.count(n) > 1}


def test_guard_cli_skips_and_notes_the_line(tmp_path, capsys):
    f = tmp_path / "managed.conf"
    f.write_text(_prod_like())
    args = ["splice", str(f), "--public-base", "https://neo.example.com",
            "--apps-domain", "apps.neo.example.com", "--feed-host", "updates.neo.example.com",
            "--legacy-hosts", "old.example.com"]
    assert nn.main(args) == 0
    cap = capsys.readouterr()
    assert "skipping host vhost: neo.example.com" in cap.err and "at line" in cap.err
    assert "skipping apps vhost: *.apps.neo.example.com" in cap.err
    names = _server_names(cap.out)
    assert not {n for n in names if names.count(n) > 1}
    assert nn.main(args + ["--strict"]) == 3
    cap = capsys.readouterr()
    assert cap.out == "" and "refusing host vhost" in cap.err


def test_guard_clean_conf_is_unchanged(tmp_path, capsys):
    head = "client_max_body_size 100m;\n\nserver {\n    server_name other.example.org;\n    listen 80;\n}\n"
    for conf in (head, head + "\n" + nn.render(INPUTS)):
        assert nn.outside_conflicts(conf, INPUTS) == {}
        f = tmp_path / "c.conf"
        f.write_text(conf)
        assert nn.main(["splice", str(f), "--strict", "--public-base", "https://neo.example.com",
                        "--apps-domain", "apps.neo.example.com",
                        "--feed-host", "updates.neo.example.com",
                        "--legacy-hosts", "old.example.com"]) == 0
        cap = capsys.readouterr()
        assert cap.err == ""
        assert cap.out == nn.splice(conf, nn.render(INPUTS))
    assert nn.render(INPUTS, skip={}) == nn.render(INPUTS)


@pytest.mark.parametrize("outside,role", [
    ("server { server_name *.apps.neo.example.com; }\n", "apps"),
    ("server { server_name .apps.neo.example.com; }\n", "apps"),
    ("server { server_name ~*^.+\\.apps\\.neo\\.example\\.com$; }\n", "apps"),
    ("server { server_name a.example.org updates.neo.example.com; }\n", "feed"),
    ("server {\n  server_name old.example.com;\n}\n", "old.example.com"),
    # a broader nginx wildcard beats our regex for every app host
    ("server { server_name *.example.com; }\n", "apps"),
])
def test_guard_recognises_every_form(outside, role):
    assert set(nn.outside_conflicts(outside, INPUTS)) == {role}


@pytest.mark.parametrize("outside", [
    "# server { server_name neo.example.com; }\n",                  # commented out
    "server { server_name *.neo.example.org; }\n",                  # other domain
    "server { server_name exact-app.apps.neo.example.com; }\n",     # one app, not the wildcard
    "server { server_name ~^neo\\.example\\.com\\.evil\\.org$; }\n",
    "server { server_name x.neo.example.com; }\n",
])
def test_guard_ignores_non_conflicts(outside):
    assert nn.outside_conflicts(outside, INPUTS) == {}


def test_guard_ignores_blocks_inside_its_own_region():
    once = nn.splice("", nn.render(INPUTS))
    assert nn.outside_conflicts(once, INPUTS) == {}


# --------------------------------------- legacy host: OAuth connect bounce

_BOUNCE = r"~ ^/(auth/(slack|notion|salesforce|github)|connections/github)/callback$"


def test_legacy_bounces_sessionless_connect_callbacks_to_public_host(region):
    leg = _block(region, "old.example.com")
    loc = _location(leg, _BOUNCE)
    assert 'if ($cookie_vulcan_session = "") { return 302 https://neo.example.com$request_uri; }' in loc
    # with a session it is still served here, exactly like before
    assert "proxy_pass http://127.0.0.1:8443" in loc
    assert "proxy_set_header X-Forwarded-Host $host" in loc
    pat = re.compile(_BOUNCE[2:])
    for path in ("/auth/slack/callback", "/auth/notion/callback", "/auth/salesforce/callback",
                 "/auth/github/callback", "/connections/github/callback"):
        assert pat.match(path), path
    # sign-in callbacks build their URL from the current host: never bounced
    for path in ("/auth/google/callback", "/auth/microsoft/callback", "/auth/slack/callback/x"):
        assert not pat.match(path), path
    # only the legacy host bounces
    assert "cookie_vulcan_session" not in _block(region, "neo.example.com")


def test_legacy_bounces_static_pages_but_serves_their_assets(region):
    leg = _block(region, "old.example.com")
    loc = _location(leg, _STATIC)
    assert "if ($neo_page_method) { return 301 https://neo.example.com$request_uri; }" in loc
    assert "proxy_pass http://127.0.0.1:8443" in loc
    pat = re.compile(_STATIC[2:])
    for path in ("/static/site-q4-newsletter/blog-x.html", "/static/site/index.htm", "/static/site/"):
        assert pat.match(path), path
    for path in ("/static/site/main.js", "/static/site/style.css", "/static/site/img.png",
                 "/api/static/x.html", "/staticx/a.html"):
        assert not pat.match(path), path
    assert "location ~ ^/static/" not in _block(region, "neo.example.com")
