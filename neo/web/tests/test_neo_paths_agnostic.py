"""Path-agnostic code (lane neopaths).

Prompts, hints and launch sites ask ``neo.core.paths`` for the code dir, the
venv and the env file instead of spelling them. These tests pin the resolver
(NEO_HOME / NEO_PYTHON move everything) and a lint that fails when an install
path or a per-service venv spelling lands in ``neo/``.

The patterns are assembled at runtime so this file is not its own hit.
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
NEO = ROOT / "neo"

from neo.core import paths  # noqa: E402


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("NEO_PYTHON", "NEO_HOME", "NEO_DATA", "NEO_ENV_FILE"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


# --- the resolver ----------------------------------------------------------

def test_home_override_moves_tree_and_venv(clean_env, tmp_path):
    clean_env.setenv("NEO_HOME", str(tmp_path))
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    assert paths.deployed_path("tools", "detach.py") == f"{tmp_path}/tools/detach.py"
    assert paths.venv_python() == str(py)
    # home-relative inside a `cd <home> &&` snippet
    assert paths.venv_cmd() == ".venv/bin/python"
    assert paths.venv_cmd("pip") == ".venv/bin/pip"
    assert paths.render_paths("<<REPO>>/x") == f"{tmp_path}/x"
    assert paths.render_paths("cd <<REPO>> && <<PY>> tools/x.py") == \
        f"cd {tmp_path} && .venv/bin/python tools/x.py"


def test_python_override_is_absolute_everywhere(clean_env, tmp_path):
    py = tmp_path / "venv" / "bin" / "python"
    clean_env.setenv("NEO_PYTHON", str(py))
    assert paths.venv_python() == str(py)
    assert paths.venv_cmd() == str(py)
    assert paths.venv_bin("playwright") == str(py.parent / "playwright")
    assert paths.render_paths("<<PIP>> install x") == f"{py.parent / 'pip'} install x"


def test_render_paths_leaves_heredocs_alone():
    s = "<<'PY'\nprint(1)\nPY\n<<EOF"
    assert paths.render_paths(s) == s


def test_scheduled_jobs_honour_neo_python(clean_env, tmp_path):
    from neo.domain import scheduled_jobs as sj
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        class R:
            returncode, stdout, stderr = 0, "", ""
        return R()

    class Store:
        def record_scheduled_job_run(self, *a, **k):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: None

    job = dict(sj.SEED_JOBS[0])
    py = tmp_path / "py" / "bin" / "python"
    clean_env.setenv("NEO_PYTHON", str(py))
    sj.run_job(Store(), job, root=tmp_path, runner=fake_run)
    assert seen["argv"][0] == str(py)


def test_ui_hint_strips_the_code_dir(clean_env, tmp_path, monkeypatch):
    from neo.web.routes import tasks
    clean_env.setenv("NEO_HOME", str(tmp_path / "code"))
    clean_env.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(tasks, "_REPO_PREFIX_RE", None)
    rx = tasks._repo_prefix_re()
    assert rx.sub("", f"{tmp_path}/code/tools/x.py") == "tools/x.py"
    ws = str(paths.workspace_base()).rstrip("/")
    assert rx.sub("", f"{ws}/thread-1/a.md") == "a.md"
    monkeypatch.setattr(tasks, "_REPO_PREFIX_RE", None)


# --- no placeholder ever reaches a model -----------------------------------

def _prompt_strings():
    out = {}
    sp = importlib.import_module("neo.core.shared_prompts")
    out.update({f"shared_prompts.{k}": v for k, v in vars(sp).items()
                if k.isupper() and isinstance(v, str)})
    out["neo.core.runner._WRAPUP_MESSAGE"] = importlib.import_module("neo.core.runner")._WRAPUP_MESSAGE
    out["neo.core.workspace_guard.GUARD_PREAMBLE"] = importlib.import_module(
        "neo.core.workspace_guard").GUARD_PREAMBLE
    out["agent_loop.GUARDED_TOOLS_NOTE"] = importlib.import_module(
        "neo.core.agent_loop").GUARDED_TOOLS_NOTE
    return out


def test_no_unrendered_path_placeholder_in_prompts():
    bad = [k for k, v in _prompt_strings().items()
           if re.search(r"<<(REPO|PY|PIP|PLAYWRIGHT)>>", v)]
    assert not bad, bad


def test_prompts_name_the_resolved_tree():
    s = _prompt_strings()
    # Command snippets now use the `neo` CLI (lane neocli); what still names
    # the tree must name the RESOLVED one.
    # SECURITY_POLICY renders at import, under whatever NEO_DATA the FIRST
    # importer had (other tests move it); so the constant must name AN env
    # file, and the renderer must name THIS process's env file.
    sp = importlib.import_module("neo.core.shared_prompts")
    assert re.search(r"7\. Modify /\S+/neo\.env\b", s["shared_prompts.SECURITY_POLICY"])
    assert str(paths.env_file()) in sp._render("Modify <<ENV_FILE>> never.")
    assert f"cat {paths.deployed_path()}/neo/core/cards/" in s["shared_prompts.CARD_POLICY_INDEX"]
    assert "neo detach launch" in s["neo.core.runner._WRAPUP_MESSAGE"]


# --- the lint ---------------------------------------------------------------
# No install-path literal and no per-service venv spelling in neo/ product
# code. A genuinely non-install path carries an `install-path-ok:` pragma.

_SEP = "/"
_LITERAL_RX = re.compile(
    r"(?<![\w.~-])" + _SEP + r"(?:" + "r" + r"oot" + _SEP + "echo" + r"bot\b"
    + r"|" + "h" + r"ome" + _SEP + r"(?:echo|neo)\b"
    + r"|" + "s" + r"rv" + _SEP + r"(?:echo|neo)\b"
    + r"|" + "o" + r"pt" + _SEP + r"(?:echo|neo)\b)"
    + r"|\b" + "slack" + r"bot" + _SEP + r"\.venv\b")
_PRAGMA = "install-path-ok:"


def literal_hits(root: Path = NEO) -> list[str]:
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        if p.suffix not in (".py", ".sh") or not p.is_file():
            continue
        parts = set(p.parts)
        if "tests" in parts or "__pycache__" in parts or p.name.startswith("test_") \
                or p.name == "conftest.py":
            continue
        for i, line in enumerate(p.read_text(errors="ignore").splitlines(), 1):
            if _PRAGMA not in line and _LITERAL_RX.search(line):
                out.append(f"{p.relative_to(root.parent)}:{i}")
    return out


def test_no_hardcoded_install_or_venv_path_in_neo():
    bad = literal_hits()
    assert not bad, ("hardcoded install / venv path — use neo.core.paths:\n"
                     + "\n".join(bad))


def test_the_lint_catches_a_new_literal(tmp_path):
    """Mutation check: plant one literal in a copy and the lint must fire."""
    fake = tmp_path / "neo" / "core"
    fake.mkdir(parents=True)
    (fake / "clean.py").write_text("X = 1\n")
    assert literal_hits(tmp_path / "neo") == []
    code = _SEP + "r" + "oot" + _SEP + "echo" + "bot"
    venv = "slack" + "bot" + _SEP + ".venv"
    (fake / "clean.py").write_text(f'CMD = "cd {code} && {venv}/bin/python x"\n')
    assert literal_hits(tmp_path / "neo") == ["neo/core/clean.py:1"]
    (fake / "clean.py").write_text(f'X = "{code}"  # {_PRAGMA} a doc example\n')
    assert literal_hits(tmp_path / "neo") == []
