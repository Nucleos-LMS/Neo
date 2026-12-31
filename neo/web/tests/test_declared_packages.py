"""Every package the shipped app imports is one an install will have.

An install builds its app environment from the root requirements.txt and
nothing else. A package somebody once added to a server by hand works there
until the next rebuild, then the feature behind it goes quiet: most of these
imports sit inside try/except, so nothing fails, it is just off. pywebpush was
that case (browser notifications, lost when the server was rebuilt).

Pure file reading. Every import counts, lazy ones too, because the lazy ones
are the ones nobody notices. A package passes when requirements.txt names it,
or when something requirements.txt names pulls it in. Having it installed is
NOT enough: that is the hand-added case.

The phone agent's own files are left out: it runs from a second environment,
covered by neo/channels/voice/tests/test_requirements_cover_imports.py. The
few of them the web app also uses are checked here.
"""
from __future__ import annotations

import ast
import importlib.metadata as md
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
VOICE = "neo/channels/voice/"
# Voice modules the web app imports into its own process.
VOICE_USED_BY_WEB = ("phone_auth.py", "pstn.py", "sms_verify.py")

# (file, package) -> why the app is fine without it. Keep this short: the
# default for a new entry is a line in requirements.txt instead.
OPTIONAL = {
    ("neo/core/passwords.py", "argon2"): "new passwords use the standard library's scrypt",
    ("neo/core/passwords.py", "bcrypt"): "new passwords use the standard library's scrypt",
    ("neo/domain/home_vm.py", "PIL"): "only for a screen wider than 2576 px; the VM's is 1440",
    ("neo/core/oauth_personal_calendar.py", "google_auth_oauthlib"):
        "a sign-in script run by hand on a laptop, which says what to install",
    ("neo/channels/sms_handler.py", "flask"): "nothing starts it; texting is neo/web/routes/sms.py",
    ("neo/channels/sms_handler.py", "twilio"): "nothing starts it; texting is neo/web/routes/sms.py",
}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line.split("#", 1)[0].strip())
        if m:
            out.add(_norm(m.group(0)))
    return out


def _closure(names: set[str]) -> set[str]:
    """The named distributions plus everything they require."""
    seen, todo = set(), list(names)
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        seen.add(n)
        try:
            reqs = md.distribution(n).requires or []
        except md.PackageNotFoundError:
            continue
        todo += [_norm(re.split(r"[<>=!~\[; (]", r)[0]) for r in reqs if "extra ==" not in r]
    return seen


def _first_party(root: str, file: Path) -> bool:
    # Bare names some modules use for their neighbours or for tools/.
    places = (REPO, REPO / "tools", REPO / "neo/core", REPO / "neo/domain", file.parent)
    return any((p / f"{root}.py").is_file() or (p / root).is_dir() for p in places)


def _imports(file: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names = [node.module]
        else:
            continue
        for n in names:
            out.setdefault(n.split(".")[0], node.lineno)
    return out


def _shipped() -> list[Path]:
    files = []
    for f in sorted((REPO / "neo").rglob("*.py")):
        rel = f.relative_to(REPO).as_posix()
        if {"tests", "node_modules", ".venv", "__pycache__"} & set(f.relative_to(REPO).parts):
            continue
        if rel.startswith(VOICE) and f.name not in VOICE_USED_BY_WEB:
            continue
        files.append(f)
    return files


def _undeclared(requirements: str, files: list[Path]) -> dict[tuple[str, str], int]:
    have = _closure(_declared(requirements))
    dists = md.packages_distributions()
    out = {}
    for f in files:
        for root, line in _imports(f).items():
            if root in sys.stdlib_module_names or root == "neo":
                continue
            if ({_norm(d) for d in dists.get(root, [])} | {_norm(root)}) & have:
                continue
            if _first_party(root, f):
                continue
            out[(f.relative_to(REPO).as_posix(), root)] = line
    return out


def _requirements() -> str:
    return (REPO / "requirements.txt").read_text()


def test_every_import_is_declared_or_listed_as_optional():
    files = _shipped()
    assert len(files) > 100, "the scan found almost no code; it is not looking in the right place"
    bad = {k: n for k, n in _undeclared(_requirements(), files).items() if k not in OPTIONAL}
    assert not bad, "not in requirements.txt: " + ", ".join(
        f"{pkg} ({f}:{n})" for (f, pkg), n in sorted(bad.items()))


def test_the_optional_list_has_no_stale_entries():
    stale = set(OPTIONAL) - set(_undeclared(_requirements(), _shipped()))
    assert not stale, f"no longer needed: {sorted(stale)}"


def test_a_package_added_by_hand_does_not_count():
    """Installed here, named by nobody: exactly how pywebpush got lost."""
    text = "\n".join(ln for ln in _requirements().splitlines()
                     if not ln.lower().startswith("playwright"))
    missing = {pkg for _f, pkg in _undeclared(text, _shipped())}
    assert "playwright" in missing
