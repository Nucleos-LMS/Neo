"""No hardcoded deployment hostname in the product.

Why this exists: a deployment's own hostname can creep back into the product
as a default (a smoke-harness base URL, nginx copies, docs, scratch probes)
after it has been removed. The instance host is per deployment. Hosts come from config: org
setting ``public_base_url`` / ``apps_base_domain`` (``neo/core/public_urls.py``)
and the installer's ``--domain``.

This file names NO organisation: listing forbidden hosts as literals would
make the guard itself ship one org's data. Two checks instead:

1. SHIPPED FILES (deny by default, runs everywhere incl. CI). Every host in a
   URL (``http(s)://``, ``ws(s)://``) or an nginx ``server_name`` in a file
   that can ship in a release must be a reserved/placeholder name (RFC 2606 /
   6761: example.*, *.example, *.invalid, *.test, *.localhost, localhost,
   *.local) or a public third-party service in VENDOR, the APIs and
   standards Neo integrates with, which are the same for every deployment.
   A deployment host is neither, so ANY instance's hostname fails here,
   whoever the instance belongs to.

2. EVERY TRACKED FILE (deployment-aware, runs where the deployment's leak
   roster is installed). The non-shipping ops tree (tools/, docs/, nginx
   copies) is where the regressions actually landed, and it may legitimately
   carry vendor or partner hosts, so a deny-by-default list does not fit it.
   Instead it must not name THIS deployment's own domains, read at test time
   from the gitignored roster (``domain:`` lines in
   neo/release/leak_roster.txt or $NEO_LEAK_ROSTER) — the org data stays in
   the deployment, never in the repo. Skipped when no roster is installed.

Out of scope, on purpose: test files (a test may need a host to prove it is
rewritten), bugs/ and docs/history/ (dated records), and email addresses
(people, not hosts; the release leak scanner governs those).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# --------------------------------------------------------------- scope

SKIP_DIRS = ("bugs/", "docs/history/")
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|\.(test|spec)\.[a-z]+$")
# Lockfiles carry package-registry tarball URLs, not configuration.
LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml")


def _tracked() -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"],
                             capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout (release artifacts are covered by neo_leakcheck)")
    return [p for p in out.decode().split("\0") if p]


def _in_scope(rel: str) -> bool:
    return (not rel.startswith(SKIP_DIRS) and not TEST_FILE.search(rel)
            and not rel.endswith(LOCKFILES))


def _excludes(root: Path = REPO) -> list[str]:
    path = root / "neo" / "release" / "EXCLUDE"
    if not path.is_file():
        return []
    return [ln.strip() for ln in path.read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def _is_excluded(rel: str, patterns: list[str]) -> bool:
    tools = str(REPO / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import neo_release  # noqa: WPS433 — the release builder's own matcher
    return neo_release.is_excluded(rel, patterns)


def _read(rel: str, root: Path) -> str | None:
    path = root / rel
    if not path.is_file():           # deleted in the working tree
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None                  # binary


# ------------------------------------------------- check 1: shipped files

# A host in a URL (optional userinfo skipped) or every name on a server_name line.
URL_HOST = re.compile(
    r"\b(?:https?|wss?)://(?:[^/\s'\"@]*@)?(\*?[a-z0-9][a-z0-9.*-]*\.[a-z][a-z0-9-]*)", re.I)
SERVER_NAME = re.compile(r"\bserver_name\s+([^;\n]+);")

# Reserved / placeholder names (RFC 2606, RFC 6761, mDNS).
RESERVED_SUFFIXES = (".example", ".invalid", ".test", ".localhost", ".local")
RESERVED_DOMAINS = {"example.com", "example.org", "example.net", "localhost"}

# Public third-party services and standards bodies: the same host for every
# deployment, so naming one is not a deployment default. Registrable domains;
# subdomains match. Grouped by why they appear.
VENDOR = frozenset({
    # integrations Neo calls (APIs, OAuth, webhooks)
    "anthropic.com", "openai.com", "groq.com", "openrouter.ai",
    "googleapis.com", "google.com", "gstatic.com", "youtube.com",
    "youtube-nocookie.com", "microsoft.com", "microsoftonline.com", "azure.com",
    "office.com", "office365.com", "botframework.com", "slack.com", "twilio.com",
    "deepgram.com", "elevenlabs.io", "github.com", "githubusercontent.com",
    "github.io", "read.ai", "salesforce.com", "clickup.com", "notion.com",
    "notion.so", "hubspot.com", "hubapi.com", "hellosign.com", "drata.com",
    "brex.com", "brexapis.com", "easypost.com", "buffer.com",
    "digitalocean.com", "tailscale.com", "ts.net", "ngrok.app",
    "amazon.com", "apple.com", "linkedin.com", "facebook.com", "x.com",
    "airbnb.com", "booking.com", "hotels.com", "arcgisonline.com",
    # icon / logo lookups
    "logo.dev", "icon.horse", "duckduckgo.com", "iconify.design",
    # OS images, toolchains, connectivity probes
    "ubuntu.com", "debian.org", "nodejs.org", "nodesource.com", "ifconfig.me",
    "httpbin.org",
    # standards, licences, and vendored-library homepages
    "w3.org", "openxmlformats.org", "openoffice.org", "apache.org", "developercertificate.org",
    "mozilla.org", "chromium.org", "d3js.org", "leafletjs.com", "alpinejs.dev",
    "react.dev", "vite.dev", "oxc.rs", "swc.rs", "bluebubbles.app",
    # the free address service an install without --domain uses (neo/install/access.sh)
    "sslip.io",
    # Neo's own public home page and guide: every install links to the same one
    "yourneo.ai",
})

# The public website credits the company that makes Neo. This file and host only.
CREDIT = {("site/index.html", "www.nucleos.com"), ("site/gen_docs.py", "www.nucleos.com")}


def _host_ok(host: str) -> bool:
    h = host.lower().strip(".").lstrip("*.")
    if h.endswith(RESERVED_SUFFIXES):
        return True
    labels = h.split(".")
    suffixes = {".".join(labels[i:]) for i in range(len(labels))}
    return bool(suffixes & (RESERVED_DOMAINS | VENDOR))


def _hosts(text: str):
    for n, line in enumerate(text.splitlines(), 1):
        for m in URL_HOST.finditer(line):
            yield n, m.group(1)
        for m in SERVER_NAME.finditer(line):
            for name in m.group(1).split():
                if "." in name and not name.startswith(("$", "~")):
                    yield n, name


def scan_shipped(files: list[str], root: Path = REPO,
                 excludes: list[str] | None = None) -> list[str]:
    excludes = _excludes(root) if excludes is None else excludes
    found: list[str] = []
    for rel in files:
        if not _in_scope(rel) or _is_excluded(rel, excludes):
            continue
        text = _read(rel, root)
        if text is None:
            continue
        found.extend(f"{rel}:{n}: {h}" for n, h in _hosts(text)
                     if not _host_ok(h) and (rel, h.lower()) not in CREDIT)
    return found


def test_no_deployment_host_in_shipped_files():
    found = scan_shipped(_tracked())
    assert not found, (
        "hardcoded hostname in a file that ships in every release. A deployment's "
        "host is per instance: read it from config (org_config.public_base_url(), "
        "public_urls.apps_host_template(), the installer's --domain), or use a "
        "reserved placeholder (example.org, *.example, *.invalid). If it is a "
        "public third-party API every deployment calls, add its registrable "
        "domain to VENDOR.\n  " + "\n  ".join(found[:40]))


# ------------------------------------- check 2: this deployment's domains

# Files that are records of the deployment they live in, by path (paths name
# no organisation). An entry that no longer matches FAILS, so it only shrinks.
ALLOW: dict[str, str] = {
    "site/index.html":
        "the public website's credit line links the company that makes Neo. "
        "No instance serves it (neo/release/EXCLUDE.artifact-only).",
    "site/gen_docs.py":
        "the same credit line on the public docs pages.",
}


def _roster_domains() -> list[str]:
    env = os.environ.get("NEO_LEAK_ROSTER")
    path = Path(env) if env else REPO / "neo" / "release" / "leak_roster.txt"
    if not path.is_file():
        main = _main_checkout()
        path = main / "neo" / "release" / "leak_roster.txt" if main else path
    try:
        text = path.read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        kind, sep, term = line.strip().partition(":")
        if sep and kind.strip() == "domain" and term.strip():
            out.append(term.strip().lower())
    return out


def _main_checkout() -> Path | None:
    """A worktree has no copy of the gitignored roster; the main checkout does."""
    try:
        common = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "--path-format=absolute",
             "--git-common-dir"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(common).parent if common else None


def own_host_pattern(domains: list[str]) -> re.Pattern:
    """A host under one of `domains`: bare or with subdomains (incl. "*.apps..."),
    never the domain part of an email and never the tail of a longer label."""
    alt = "|".join(re.escape(d) for d in sorted(domains, key=len, reverse=True))
    return re.compile(rf"(?<![@\w.-])(?:\*\.)?(?:[a-z0-9-]+\.)*(?:{alt})(?![\w-])", re.I)


def scan_own(files: list[str], pattern: re.Pattern, root: Path = REPO) -> list[str]:
    found: list[str] = []
    for rel in files:
        if not _in_scope(rel) or rel in ALLOW:
            continue
        text = _read(rel, root)
        if text is None:
            continue
        found.extend(f"{rel}:{n}: {m.group(0)}"
                     for n, line in enumerate(text.splitlines(), 1)
                     for m in pattern.finditer(line))
    return found


def _own_or_skip() -> re.Pattern:
    domains = _roster_domains()
    if not domains:
        pytest.skip("no leak roster on this box: the deployment's own domains are unknown "
                    "(check 1 still covers every shipped file)")
    return own_host_pattern(domains)


def test_no_own_deployment_host_anywhere():
    pattern = _own_or_skip()
    found = scan_own(_tracked(), pattern)
    assert not found, (
        "this deployment's own hostname in a tracked file. The instance host "
        "comes from config, never a literal; docs use an example.org "
        "placeholder.\n  " + "\n  ".join(found[:40]))


def test_allowlist_is_not_stale():
    pattern = _own_or_skip()
    tracked = set(_tracked())
    stale = [rel for rel in ALLOW
             if rel not in tracked or not any(True for _ in pattern.finditer(_read(rel, REPO) or ""))]
    assert not stale, f"drop these from ALLOW, they no longer need it: {stale}"


# ------------------------------------------------------------ unit + mutation

@pytest.mark.parametrize("host,ok", [
    ("api.anthropic.com", True),
    ("login.microsoftonline.com", True),
    ("example.org", True),
    ("neo.example.org", True),
    ("old.example.org.evil.example", True),
    ("apps.neo.invalid", True),
    ("localhost", True),
    ("*.apps.example.org", True),
    ("neo.some-org.dev", False),
    ("anthropic.com.attacker.dev", False),
    ("notanthropic.com", False),
])
def test_host_ok(host, ok):
    assert _host_ok(host) is ok


@pytest.mark.parametrize("line,hosts", [
    ("BASE = 'https://neo.acme-corp.dev/x'", ["neo.acme-corp.dev"]),
    ("wss://user:pw@voice.acme-corp.dev:443/ws", ["voice.acme-corp.dev"]),
    ("server_name neo.acme-corp.dev *.apps.neo.acme-corp.dev;",
     ["neo.acme-corp.dev", "*.apps.neo.acme-corp.dev"]),
    ("server_name _;", []),
    ("mail someone@acme-corp.dev", []),
])
def test_hosts_extracted(line, hosts):
    assert [h for _, h in _hosts(line)] == hosts


@pytest.mark.parametrize("line,hit", [
    ("BASE = 'https://neo.acme-corp.dev'", "neo.acme-corp.dev"),
    ("server_name *.apps.neo.acme-corp.dev;", "*.apps.neo.acme-corp.dev"),
    ("see acme-corp.dev", "acme-corp.dev"),
    ("mail someone@acme-corp.dev", None),
    ("ops@apps.acme-corp.dev", None),
    ("https://not-acme-corp.dev", None),
])
def test_own_host_pattern(line, hit):
    m = own_host_pattern(["acme-corp.dev"]).search(line)
    assert (m.group(0) if m else None) == hit


def test_shipped_guard_catches_a_reintroduced_default(tmp_path):
    """Mutation check: any instance's host as a default in shipped code fails;
    the same literal in a non-shipping (EXCLUDE'd) path or a test does not."""
    rel = "neo/core/defaults.py"
    (tmp_path / "neo/core").mkdir(parents=True)
    (tmp_path / rel).write_text("BASE = os.environ.get('BASE', 'https://neo.acme-corp.dev')\n")
    assert scan_shipped([rel], tmp_path, excludes=[]) == [f"{rel}:1: neo.acme-corp.dev"]
    assert scan_shipped([rel], tmp_path, excludes=["neo/core/defaults.py"]) == []
    assert scan_shipped(["neo/web/tests/x.py", rel], tmp_path, excludes=[]) == [
        f"{rel}:1: neo.acme-corp.dev"]


def test_own_guard_catches_a_reintroduced_default(tmp_path):
    """Mutation check: put a smoke-harness default back in a NON-shipping file
    and the deployment-aware scan must still fail (that is where it regressed)."""
    rel = "tools/smoke/run.mjs"
    (tmp_path / "tools/smoke").mkdir(parents=True)
    (tmp_path / rel).write_text("const BASE = opt('--base', 'https://echo.acme-corp.dev')\n")
    pat = own_host_pattern(["acme-corp.dev"])
    assert scan_own([rel], pat, tmp_path) == [f"{rel}:1: echo.acme-corp.dev"]
    assert scan_own(["neo/web/tests/x.py", rel], pat, tmp_path) == [
        f"{rel}:1: echo.acme-corp.dev"]
