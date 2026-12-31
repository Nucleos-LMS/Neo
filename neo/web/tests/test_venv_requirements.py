"""The packaged app venv must import everything the session worker imports.

neo_update.ensure_venvs builds the one app venv from the root requirements.txt
ONLY, and neo-sessions runs from that venv. On the staging reinstall
it had no fastapi: the worker's lazy ``from neo.web.routes import
tasks`` failed on every turn, so delivery fell back to "minimal" and replies
showed the raw [SUMMARY]/[TITLE] trailer. Prod never saw it because its venv
was topped up by hand.

The check imports the worker's modules in a child interpreter that REFUSES any
third-party top-level module not provided by a distribution that
the root requirements.txt declares (or one of their dependencies), so what the
test venv happens to have installed cannot hide a missing line.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

# What the session worker imports, at module level and lazily on every turn.
WORKER_MODULES = (
    "neo.web.session_worker",
    "neo.web.routes.tasks",      # context build, origin, status, trailer delivery
    "neo.web.turn_meta",         # the [SUMMARY]/[TITLE]/[TOOLS] parser
    "neo.web.neo_session",
    "neo.core.runner",
    "neo.domain.scheduled_jobs",
)

PROBE = textwrap.dedent(r'''
    import importlib, importlib.metadata as md, re, sys
    from pathlib import Path
    repo, req = Path(sys.argv[1]), Path(sys.argv[2])
    norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()
    stack = []
    for ln in req.read_text().splitlines():
        ln = ln.split("#")[0].strip()
        if ln and not ln.startswith("-"):
            stack.append(norm(re.split(r"[<>=!~\[; ]", ln)[0]))
    seen = set()
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        try:
            d = md.distribution(n)
        except md.PackageNotFoundError:
            continue
        for r in d.requires or []:
            if "extra ==" not in r:
                stack.append(norm(re.split(r"[<>=!~\[; (]", r)[0]))
    allowed = {m for m, ds in md.packages_distributions().items()
               if any(norm(x) in seen for x in ds)}

    class Undeclared:
        def find_spec(self, name, path=None, target=None):
            top = name.split(".")[0]
            if (top in sys.stdlib_module_names or top in sys.builtin_module_names
                    or top in allowed or top.startswith("_sysconfigdata")
                    or top == "_distutils_hack"
                    or (repo / top).is_dir() or (repo / (top + ".py")).is_file()):
                return None
            raise ModuleNotFoundError(
                f"No module named {top!r} (not declared by {req.name})", name=top)

    sys.meta_path.insert(0, Undeclared())
    sys.path.insert(0, str(repo))
    for m in sys.argv[3:]:
        importlib.import_module(m)
    print("IMPORTS-OK")
''')


def _probe(req: Path, *modules: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "VULCAN_ENV": "test", "NEO_ALLOW_ANY_BRANCH": "1",
           "HOME": str(Path.home())}
    return subprocess.run([sys.executable, "-I", "-c", PROBE, str(REPO), str(req), *modules],
                          capture_output=True, text=True, timeout=300, cwd=str(REPO), env=env)


def test_root_requirements_cover_the_session_worker():
    r = _probe(REPO / "requirements.txt", *WORKER_MODULES)
    assert "IMPORTS-OK" in r.stdout, (r.stdout + r.stderr)[-1500:]


def test_root_requirements_declare_fastapi():
    # The specific line the staging venv lacked, so a future trim says why.
    lines = [ln.split("#")[0].strip().lower()
             for ln in (REPO / "requirements.txt").read_text().splitlines()]
    assert any(ln.startswith("fastapi") for ln in lines)


def test_probe_catches_an_undeclared_import(tmp_path):
    """The probe itself is not a no-op: with fastapi left out it refuses."""
    req = tmp_path / "requirements.txt"
    req.write_text("\n".join(ln for ln in
                             (REPO / "requirements.txt").read_text().splitlines()
                             if not ln.strip().lower().startswith("fastapi")) + "\n")
    r = _probe(req, "neo.web.routes.tasks")
    assert "IMPORTS-OK" not in r.stdout
    assert "fastapi" in r.stderr
