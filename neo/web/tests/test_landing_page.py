"""Signed-out landing page: downloads, screenshot gallery, open-source state.

The page is public, so these pin what it may and may not say:

* the install one-liners name THIS server, never a hardcoded host;
* a desktop build is linked ONLY when this server actually has it
  (``desktop_install.availability``), so nobody gets a 404 halfway through an
  install, and the pre-0.7.0 ``Echo-*`` names are never offered;
* iOS and Android are "coming soon", with no store links;
* the screenshot gallery renders only from files that exist;
* there is no dead "View on GitHub" link before the source release.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import jinja2

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.routes import desktop_install, home  # noqa: E402

TEMPLATES = _ROOT / "neo" / "web" / "templates"

FULL = {"mac": True, "mac_arm64": True, "mac_x64": True, "win": True,
        "win_installer": "Neo-Setup.exe", "version": "0.7.2",
        "mac_zip_arm64": "Neo-mac-AppleSilicon.zip", "mac_zip_x64": "Neo-mac-Intel.zip"}


def _render(**ctx):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES)), autoescape=True)
    env.globals["brand"] = lambda *a, **k: "Neo"
    base = {"org_name": "", "org_domain": "", "install_origin": "",
            "dl": dict(home._NO_DOWNLOADS), "screenshots": []}
    base.update(ctx)
    return env.get_template("landing.html").render(**base)


def test_install_commands_name_this_server():
    html = _render(install_origin="https://neo.example.test", dl=FULL)
    assert "curl -fsSL https://neo.example.test/static/desktop/install.sh | bash" in html
    assert "irm https://neo.example.test/static/desktop/install.ps1 | iex" in html
    assert 'href="/static/desktop/Neo-Setup.exe"' in html
    assert 'href="/static/desktop/Neo-mac-AppleSilicon.zip"' in html
    assert "current version 0.7.2" in html
    assert "org7.example" not in html


def test_unpublished_builds_are_not_linked():
    html = _render(install_origin="https://neo.example.test")
    assert "install.sh" not in html and "install.ps1" not in html
    assert "/static/desktop/" not in html
    assert html.count("not published on this server yet") == 1       # the Mac app
    assert 'Windows <span class="soon-chip">Coming soon</span>' in html
    assert "Windows, iOS and Android coming soon" in html
    assert "macOS &middot; Windows" not in html
    # The browser card is always there.
    assert 'href="/login">Open Neo</a>' in html


def test_never_offers_legacy_echo_builds():
    html = _render(dl=FULL)
    assert "Echo-Setup.exe" not in html and "Echo-mac" not in html


def test_mobile_is_coming_soon_not_downloadable():
    html = _render(dl=FULL)
    assert "iPhone and iPad" in html and "Android" in html
    assert html.count("Coming soon") >= 2
    assert "apps.apple.com" not in html and "play.google.com" not in html


def test_gallery_only_when_screenshots_exist():
    assert "shot-grid" not in _render(screenshots=[])
    html = _render(screenshots=[{"src": "/static/echo-landing/shots/01-a.png", "caption": "Inbox"}])
    assert "shot-grid" in html and "01-a.png" in html and "Inbox" in html


def test_the_only_github_link_is_the_public_repo():
    import re
    html = _render()
    assert re.findall(r'href="([^"]*github[^"]*)"', html) == ["https://github.com/Nucleos-LMS/Neo"]


def test_landing_js_is_external_for_csp():
    html = _render()
    assert '<script src="/static/echo-landing/landing.js" defer></script>' in html
    assert "<script>" not in html and " onclick=" not in html and " style=" not in html


def test_landing_shots_reads_dir(tmp_path, monkeypatch):
    (tmp_path / "02-b.png").write_bytes(b"x")
    (tmp_path / "01-a.png").write_bytes(b"x")
    (tmp_path / "01-a.txt").write_text("First\n")
    monkeypatch.setattr(home, "_LANDING_SHOTS", tmp_path)
    shots = home._landing_shots()
    assert [s["src"].rsplit("/", 1)[1] for s in shots] == ["01-a.png", "02-b.png"]
    assert shots[0]["caption"] == "First" and shots[1]["caption"] == ""


def test_downloads_follow_what_is_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_install, "_DIR", tmp_path)
    assert home._downloads()["mac"] is False and home._downloads()["win_installer"] is None
    (tmp_path / "install.sh").write_text("#!/bin/sh\n")
    (tmp_path / "Neo-mac-AppleSilicon.tgz").write_bytes(b"x")
    (tmp_path / "Neo-Setup.exe").write_bytes(b"x")
    (tmp_path / "manifest.json").write_text('{"version": "0.7.2"}')
    dl = home._downloads()
    assert dl["mac"] is True and dl["win_installer"] == "Neo-Setup.exe" and dl["version"] == "0.7.2"
    (tmp_path / "manifest.json").write_text('{"version": "<script>"}')
    assert home._downloads()["version"] is None


def test_downloads_fail_closed(monkeypatch):
    def boom():
        raise RuntimeError("unreadable")
    monkeypatch.setattr(desktop_install, "availability", boom)
    assert home._downloads() == home._NO_DOWNLOADS


def test_no_dashes_and_no_real_domains_in_copy():
    # Avery's style: no em or en dashes. Mock addresses are example.com only.
    html = _render(dl=FULL, org_name="Example Org")
    for bad in ("&mdash;", "&ndash;", "\u2014", "\u2013"):
        assert bad not in html
    assert "acme.com" not in html


def test_topo_cards_and_glass_ship_their_assets_light_and_dark():
    """Avery: some cards sit on the app's ocean-topo chart (with a
    real dark-mode sheet) and screenshots pop out of them on glass. Every
    url() the stylesheet names must exist, and the dark sheet must be wired
    under prefers-color-scheme: dark, not only light."""
    import re
    static = _ROOT / "neo" / "web" / "static" / "echo-landing"
    css = (static / "styles.css").read_text()
    for ref in set(re.findall(r"url\('(img/[^']+)'\)", css)):
        assert (static / ref).is_file(), ref
    dark = css[css.index("@media (prefers-color-scheme: dark)", css.index("Round 4")):]
    assert "topo-card-dark.svg" in dark
    html = _render()
    assert html.count("topo-card") >= 4
    assert "glass-pop" in html and "glass-panel" in html
    assert "style=" not in html and "<style" not in html


def test_pitch_sections_and_nav_anchors_exist():
    """The refreshed page: benefits, a features grid and an open
    source section, each reachable from the nav; every in-page link lands."""
    import re
    html = _render(dl=FULL)
    for sec in ("benefits", "abilities", "open-source", "download", "security", "apps"):
        assert f'id="{sec}"' in html, sec
    for href in set(re.findall(r'href="#([a-z-]+)"', html)):
        assert f'id="{href}"' in html, href
    assert html.count('class="ed glass-tile"') >= 9


def test_open_source_claims_match_the_repo_and_link_nothing_dead():
    html = _render()
    assert "Apache" in html
    # The LICENSE the page names is the one in the repo.
    assert "Apache License" in (_ROOT / "LICENSE").read_text()[:200]
    assert "Public source link coming soon" not in html
    # The only GitHub address on the page is the public repo itself.
    assert html.count("github.com") == 2
    assert '<a href="https://github.com/Nucleos-LMS/Neo">github.com/Nucleos-LMS/Neo</a>' in html
    assert '<a href="https://yourneo.ai/docs/self-host/">Set up your own server</a>' in html
    assert '<a href="https://yourneo.ai/docs/">Docs</a>' in html


STYLES = _ROOT / "neo" / "web" / "static" / "echo-landing" / "styles.css"


def _phone_rules():
    """The CSS of the LAST ``@media (max-width: 760px)`` block that mentions
    ``rule`` wins, so collect every phone-width block in source order."""
    import re
    css = STYLES.read_text()
    blocks = []
    for m in re.finditer(r"@media \(max-width: 760px\)\s*\{", css):
        depth, i = 1, m.end()
        while depth and i < len(css):  # an unclosed block runs to EOF
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        blocks.append(css[m.end():i - (0 if depth else 1)])
    return css, blocks


def test_footer_links_never_wrap_a_label():
    # At 390px "Sign in" split onto two lines.
    css, blocks = _phone_rules()
    assert ".footer-links a { white-space: nowrap; }" in css
    # ...and the row itself may wrap, so nowrap labels cannot overflow.
    assert any(".footer-links { flex-wrap: wrap" in b for b in blocks)


def test_phone_hero_shows_the_phone_mockup():
    # The phone mockup was display:none at phone width: the last
    # phone-width rule for .hero-companion must show it, scaled to fit.
    _, blocks = _phone_rules()
    last = [b for b in blocks if ".hero-companion {" in b][-1]
    rule = last.split(".hero-companion {", 1)[1].split("}", 1)[0]
    assert "display: block" in rule and "display: none" not in rule
    assert "width: min(" in rule
    html = _render()
    assert 'class="phone-frame hero-companion"' in html and "hero-phone.webp" in html
