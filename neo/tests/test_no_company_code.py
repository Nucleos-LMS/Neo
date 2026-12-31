"""Guard: the code that ran one company's own operations stays out of the product.

A client health board, a security watch, a support inbox, a receipt finder, a
split of model spend, a newswire and a hiring site, and the skills and one-off
scripts beside them used to be built in. Each is now a private Neo app of the
company that needs it. An app can do all of it through the app platform (reads,
schedule, card, own page), so it never has to come back here, not even as a
bundled plugin."""
from __future__ import annotations

import re
import subprocess

from neo.core.paths import CODE_ROOT

SELF = "neo/tests/test_no_company_code.py"
SEP = r"[ _.\-]?"
NAMES = re.compile("|".join([
    f"client{SEP}health", f"security{SEP}watch", r"support[_\-]?(email|queue|notify|item)s?(?![a-z])",
    f"(clickup|inbox){SEP}support", f"clickup{SEP}clients", f"receipt{SEP}finder",
    f"spend{SEP}attribution", "press-release", "presswire", "wellfound",
    f"takeout{SEP}migrat", r"builtin_org_tiles", "org ?pulse", "PulseTile",
    r"[\"'`/](app-catalog|bid-review|rfp-research|sales-pipeline|candidate-tracking)\b",
]), re.I)

# The only places a name may stay, and why: file -> what the line must also say.
ALLOWED = {
    # an app's own "who to ask for help" address, unrelated to a support inbox
    "neo/domain/app_installs.py": r"support_email",
    "neo/web/routes/app_installs.py": r"support_email",
    "neo/web/tests/test_app_installs.py": r"support_email",
    # names of credential files a removed connection must never delete
    "neo/domain/org_apps.py": r"provider_keys\|ein_presswire|\"wellfound_session\.json\", \"provider_keys\.json\"",
    "neo/tests/test_org_apps_remove_credential_cleanup.py": r"provider_keys|github_app_client",
    "neo/web/tests/test_app_borrowed_key.py": r'"wellfound_session\.json"\]',
    # public sites where a click publishes in a person's name (one line of a long list)
    "neo/domain/browser_rule.py": r"^craigslist\.org wellfound\.com indeed\.com .*prnewswire\.com$",
    # the other guard's words for finding a service's name in the core
    "neo/tests/test_no_service_in_core.py": r"presswire|wellfound",
    "neo/tests/apps_out_baseline.json": r'"(ein_presswire|wellfound)": \d',
    # a data file of one deployment that must never ship
    "neo/release/EXCLUDE": r"neo/domain/client_health_map\.json",
}


def _found(path: str, text: str) -> list[str]:
    allowed = ALLOWED.get(path)
    out = [f"{path} (file name)"] if NAMES.search(path) else []
    for n, line in enumerate(text.splitlines(), 1):
        if NAMES.search(line) and not (allowed and re.search(allowed, line)):
            out.append(f"{path}:{n}: {line.strip()[:120]}")
    return out


def _tree() -> list[str]:
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=CODE_ROOT,
                            capture_output=True, text=True)
    if listed.returncode == 0 and listed.stdout:
        return listed.stdout.splitlines()
    skip = {"node_modules", "__pycache__", ".venv", ".git", "dist"}     # an unpacked release
    return [str(p.relative_to(CODE_ROOT)) for p in CODE_ROOT.rglob("*")
            if p.is_file() and not skip & set(p.relative_to(CODE_ROOT).parts)]


def test_no_company_operations_code_in_the_tree():
    found = []
    for name in _tree():
        path = CODE_ROOT / name
        if name == SELF or not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            text = ""
        found += _found(name, text)
    assert not found, "belongs in a private app, not here:\n" + "\n".join(found[:40])


def test_the_guard_sees_what_it_is_for():
    for line in ("from neo.domain import client_health", "class SecurityWatch:", "SUPPORT_EMAIL_INBOX",
                 "support-queue", "receiptFinder", "ein_presswire", '"wellfound"', "/model-spend/attribution spend_attribution",
                 '"rfp-research": ('):
        assert _found("neo/web/new.py", line), line
    assert _found("neo/domain/security_watch.py", "")
    assert _found("neo/domain/org_apps.py", "import client_health")      # allowed for its own line only
    assert not _found("neo/web/new.py", "support emails? no: an emailed answer about client status")
