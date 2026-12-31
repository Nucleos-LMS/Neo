"""The public website (site/): it builds, its links lead somewhere, its downloads are
the files the release carries, and only the main repository can publish it."""
from __future__ import annotations

import fnmatch
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SITE = REPO / "site"
DOWNLOAD = "https://github.com/Nucleos-LMS/Neo/releases/latest/download/"
BLOB = "https://github.com/Nucleos-LMS/Neo/blob/main/"
MAC = {"Neo-mac-AppleSilicon.zip", "Neo-mac-Intel.zip"}


def _build(out, site=SITE):
    return subprocess.run([sys.executable, str(site / "build.py"), "--out", str(out)], capture_output=True, text=True)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    out = tmp_path_factory.mktemp("site") / "out"
    r = _build(out)
    assert r.returncode == 0, r.stdout + r.stderr
    return out


def _pages(site):
    return {str(p.relative_to(site)): p.read_text() for p in sorted(site.rglob("*.html"))}


def test_every_page_is_there_and_every_local_link_leads_somewhere(site):
    pages = _pages(site)
    assert set(pages) == {"index.html", "404.html", "docs/index.html", "privacy/index.html", *(
        f"docs/{p}/index.html" for p in ("self-host", "using-neo", "people", "apps", "build-an-app", "safety", "backup-and-help"))}
    for name, t in pages.items():
        for u in re.findall(r'\b(?:href|src)="([^"]+)"', t):
            if re.match(r"(https:|mailto:|data:)", u):
                continue
            path, _, frag = u.partition("#")
            f = (site / path.lstrip("/") if path.startswith("/") else (site / name).parent / path) if path else site / name
            f = f / "index.html" if f.is_dir() else f
            assert f.is_file(), f"{name}: {u}"
            assert not frag or f'id="{frag}"' in f.read_text(), f"{name}: {u}"
    for u in re.findall(r"url\('?([^)']+)'?\)", (site / "styles.css").read_text()):
        assert u.startswith("data:") or (site / u).is_file(), u


def test_the_privacy_page_names_every_company_and_the_way_out(site):
    """Apple's listing links here. A new AI company or a changed period must reach this page."""
    from neo.core import providers, voice_sessions
    from neo.core.storage import Store
    t = re.sub(r"\s+", " ", (site / "privacy/index.html").read_text())
    shown = {"openai": "OpenAI", "gemini": "Google", "groq": "Groq", "openrouter": "OpenRouter", "anthropic": "Anthropic"}
    assert set(providers.PROVIDERS) == set(shown), "a new AI company: name it on the privacy page"
    for name in (*shown.values(), "Deepgram", "ElevenLabs", "Twilio", "Delete my account", "neosupport@nucleos.com",
                 f"after {voice_sessions.RETENTION_DAYS} days", f"waits {Store.PURGE_AFTER_DAYS} days"):
        assert name in t, name


def test_nothing_a_page_needs_comes_from_another_host_or_inline(site):
    for name, t in _pages(site).items():
        assert "script-src 'self'; style-src 'self'" in t and t.index("Content-Security-Policy") < t.index("<link"), name
        assert not re.search(r'\bsrc="(https?:)?//|rel="stylesheet" href="(https?:)?//', t), name
        assert not re.search(r"<style|\sstyle=|\son\w+=|<script(?![^>]*\bsrc=)", t), name


def test_downloads_are_the_release_files_and_windows_is_coming_soon(site):
    made = (REPO / "tools" / "publish_desktop.sh").read_text()
    assert 'Neo-mac-$MAC_NAME.zip' in made and all(n in made for n in MAC)
    texts = [*_pages(site).values(), (REPO / "README.md").read_text(), (REPO / "docs/SELF-HOST.md").read_text()]
    for t in texts:
        assert set(re.findall(re.escape(DOWNLOAD) + r"([\w.-]+)", t)) <= MAC | {"SHA256SUMS"}
        if re.search("Windows app", t):
            assert re.search(r"Windows app(?: is)?:? coming soon", t)
    # the guide may name the installer you build yourself; no page offers one to download
    assert not any("Neo-Setup" in t for t in texts[:-1])
    home = (site / "index.html").read_text()
    assert set(re.findall(re.escape(DOWNLOAD) + r"([\w.-]+)", home)) == MAC | {"SHA256SUMS"}


def test_a_page_that_no_longer_matches_the_code_stops_the_build(tmp_path):
    subprocess.run(["cp", "-r", str(SITE), str(tmp_path / "site")], check=True)
    for d in ("docs", "neo", "web", "desktop", "README.md", "ARCHITECTURE.md", "CONTRIBUTING.md", "SECURITY.md", "LICENSE"):
        (tmp_path / d).symlink_to(REPO / d)
    for name, more in (("content/self-host.md", "\n```bash\nsudo neo-made-up --now\n```\n"),
                       ("index.html", "<pre><code>sudo neo-made-up --now</code></pre>")):
        p = tmp_path / "site" / name
        before = p.read_text()
        p.write_text(before + more)
        r = _build(tmp_path / "out", tmp_path / "site")
        assert r.returncode and "neo-made-up" in r.stdout + r.stderr and not (tmp_path / "out").exists()
        p.write_text(before)


def test_the_build_never_replaces_a_folder_it_did_not_make(tmp_path):
    (tmp_path / "mine").write_text("keep")
    assert _build(tmp_path).returncode and (tmp_path / "mine").read_text() == "keep"
    r = subprocess.run([sys.executable, str(SITE / "gen_docs.py"), "--repo", str(REPO), "--base", str(SITE),
                        "--out", str(tmp_path)], capture_output=True, text=True)
    assert "already exists" in r.stderr and (tmp_path / "mine").read_text() == "keep"


def _workflow():
    text = (REPO / ".github/workflows/pages.yml").read_text()
    return text, yaml.safe_load(text)


def test_only_a_push_to_main_in_the_main_repository_publishes():
    text, wf = _workflow()
    on = wf[True]   # YAML reads the bare word "on" as true
    assert set(on) == {"push", "pull_request", "workflow_dispatch"} and on["push"]["branches"] == ["main"]
    assert "secrets." not in text and "secrets[" not in text and "inherit" not in text
    assert wf["permissions"] == {"contents": "read"} and "permissions" not in wf["jobs"]["build"]
    build, deploy = wf["jobs"]["build"], wf["jobs"]["deploy"]
    assert deploy["permissions"] == {"pages": "write", "id-token": "write"} and deploy["needs"] == "build"
    only = "github.repository == 'Nucleos-LMS/Neo' && github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"
    assert deploy["if"] == only
    # the job that can publish runs one official action and no code of its own
    assert [s["uses"].split("@")[0] for s in deploy["steps"]] == ["actions/deploy-pages"]
    assert not any("run" in s for s in deploy["steps"])
    for s in build["steps"] + deploy["steps"]:
        if "uses" in s:
            assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", s["uses"]), s["uses"]
            assert s.get("if", only) == only
        else:   # nothing an outsider can write (a title, a branch name) reaches a shell
            assert "${{" not in s["run"], s["name"]


def test_the_workflow_runs_for_every_file_the_site_is_made_from():
    _, wf = _workflow()
    paths = wf[True]["push"]["paths"]
    assert paths == wf[True]["pull_request"]["paths"]
    spec = importlib.util.spec_from_file_location("site_gen_docs", SITE / "gen_docs.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    text = "".join((SITE / p).read_text() for p in ("index.html", "404.html", *(f"content/{n}.md" for n, _ in gen.PAGES)))
    read = {*gen.SOURCES, *(f for f, _ in gen.EXTRA.values()), *re.findall(r"<!-- fact: (\S+)", text),
            *re.findall(r"\{\{include: (\S+)", text),
            *re.findall(r"(?:%s|\{GH\}/blob/main/)([\w./-]+)" % re.escape(BLOB), text)}
    assert "docs/SELF-HOST.md" in read
    # screen_words reads these two trees for the words a guide calls a button
    read |= {"web/src/pages/AppsPage.tsx", "web/src/components/live/ScheduleControl.tsx", "neo/web/templates/login.html"}
    for f in read:
        assert any(fnmatch.fnmatch(f, p) for p in paths), f"{f} is read, but a change to it does not rebuild the site"
    for p in paths:
        assert (REPO / p.removesuffix("/**")).exists(), p


def _release():
    spec = importlib.util.spec_from_file_location("neo_release_site", REPO / "tools" / "neo_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_site_is_in_the_public_source_and_not_in_the_server_package():
    rel = _release()
    for f in ("site/index.html", "site/build.py", ".github/workflows/pages.yml"):
        assert not rel.is_excluded(f, rel.load_excludes(profile="source")), f
        assert rel.is_excluded(f, rel.load_excludes(profile="artifact")), f


def test_the_apps_and_the_example_on_the_pages_are_what_the_product_gives():
    """product.json is kept in git so the site builds with plain Python; here Neo is asked again."""
    r = subprocess.run([sys.executable, str(SITE / "product_facts.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_the_apps_page_marks_what_nobody_has_tried(site):
    from neo.web import app_catalog
    import json
    apps = json.loads((SITE / "content/product.json").read_text())["apps"]
    page = (site / "docs/apps/index.html").read_text()
    assert {a["id"] for a in apps if not a["not_yet_tested"]} == set(app_catalog.TRIED_WITH_REAL_ACCOUNTS)
    assert page.count("(not yet tested)</td>") == sum(a["not_yet_tested"] for a in apps) > 0


def test_compiled_apps_stay_out_of_git():
    if subprocess.run(["git", "-C", str(REPO), "rev-parse"], capture_output=True).returncode:
        pytest.skip("not a git checkout")
    kinds = r"\.(zip|tgz|tar\.gz|exe|msi|dmg|pkg|asar|deb|rpm|AppImage|apk|ipa)$"
    kept = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True).stdout.split("\n")
    assert not [f for f in kept if re.search(kinds, f)]
    names = [*MAC, "Neo-Setup.exe", "Neo-darwin-arm64.tgz", "Neo.dmg"]
    for d in ("", "site/", "desktop/", "docs/"):
        for n in names:
            assert not subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "--no-index", d + n]).returncode, d + n
