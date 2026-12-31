"""Open-source prep: EXCLUDE profiles + the comment scrub.

* artifact profile = EXCLUDE + EXCLUDE.artifact-only (unchanged behaviour);
  source profile = EXCLUDE only, so a public source tree keeps tests/clients
  but still drops every secret / org-data path.
* tools/neo_scrub_comments.py removes "(Name, date)" attribution from COMMENTS
  only, and never changes what the code does.
* the leak gate still fails when a scrubbed name is put back.
Fictional names only.
"""
from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


nr = _load("_nr_profiles", "tools/neo_release.py")
scrub = _load("_scrub_comments", "tools/neo_scrub_comments.py")
leak = _load("_leak_profiles", "tools/neo_leakcheck.py")


# ------------------------------------------------------------ profiles

def test_artifact_is_shared_plus_artifact_only():
    shared = nr._read_globs(nr.EXCLUDE_FILE)
    art = nr.load_excludes(profile="artifact")
    extra = set(art) - set(shared)
    assert set(shared) <= set(art)
    for g in ("desktop/", "mac/", "tests/", "*/tests/"):
        assert g in extra and g not in shared


def test_default_profile_is_artifact():
    assert nr.load_excludes() == nr.load_excludes(profile="artifact")


def test_source_profile_still_drops_secrets_and_org_data():
    pats = nr.load_excludes(profile="source")
    for rel in (".env", "neo/.env", "x/state.db", "skills/users/a.md", "docs/a.md",
                "bugs/a.md", "CLAUDE.md", "neo/channels/voice/recordings/a.wav",
                "tools/nginx/site.conf", "data/workspaces/t/a"):
        assert nr.is_excluded(rel, pats), rel


def test_source_keeps_what_artifact_drops():
    src = nr.load_excludes(profile="source")
    art = nr.load_excludes(profile="artifact")
    for rel in ("neo/core/tests/test_x.py", "desktop/main.js", "mac/setup.sh"):
        assert nr.is_excluded(rel, art), rel
        assert not nr.is_excluded(rel, src), rel


def test_unknown_profile_refused():
    with pytest.raises(nr.ReleaseError):
        nr.load_excludes(profile="everything")


def test_leakcheck_exposes_profile_flag():
    assert "--profile" in (REPO / "tools" / "neo_leakcheck.py").read_text()


# ------------------------------------------------------------ scrub text

@pytest.mark.parametrize("src,want", [
    ("# IDENTITY (Dana, 2026-08-13): owns it", "# IDENTITY: owns it"),
    ("# thing (Dana Reyes, 2026-08-13, task 12) ok", "# thing ok"),
    ('# card (Dana, 2026-10-06: "record it") end', "# card end"),
    ("# Per Dana, 2026-06-09: delete again", "# delete again"),
    ("# nothing to change (see task 12)", "# nothing to change (see task 12)"),
    ("# (Python, 3.12) stays", "# (Python, 3.12) stays"),
])
def test_scrub_text(src, want):
    assert scrub.scrub_text(src) == want


# ------------------------------------------------------------ scrub files

def test_python_only_comments_change_strings_and_docstrings_do_not(tmp_path):
    f = tmp_path / "m.py"
    f.write_text(
        '"""Doc (Dana, 2026-08-13) kept."""\n'
        "X = '(Dana, 2026-08-13) kept'  # why (Dana, 2026-08-13)\n"
        "def f():\n    # note (Dana, 2026-08-13)\n    return 1\n")
    before = ast.dump(ast.parse(f.read_text()))
    new = scrub.scrub_file(f)
    assert new is not None
    assert ast.dump(ast.parse(new)) == before
    assert "'(Dana, 2026-08-13) kept'" in new and '"""Doc (Dana, 2026-08-13) kept."""' in new
    assert "# why" in new and "# note" in new
    assert new.count("Dana") == 2          # only string + docstring remain


def test_js_whole_line_comments_only(tmp_path):
    f = tmp_path / "a.ts"
    f.write_text("// pin (Dana, 2026-08-13)\nconst s = '(Dana, 2026-08-13)'\n/* x (Dana, 2026-08-13) */\n")
    new = scrub.scrub_file(f)
    assert "const s = '(Dana, 2026-08-13)'" in new
    assert new.splitlines()[0] == "// pin"


def test_unparseable_python_is_left_alone(tmp_path):
    f = tmp_path / "b.py"
    f.write_text("def (:  # (Dana, 2026-08-13)\n")
    assert scrub.scrub_file(f) is None


def test_ast_guard_blocks_a_rewrite_that_changes_code(tmp_path, monkeypatch):
    f = tmp_path / "c.py"
    f.write_text("x = 1  # (Dana, 2026-08-13)\n")
    monkeypatch.setattr(scrub, "scrub_text", lambda s: "x = 2")  # a buggy scrubber
    assert scrub.scrub_file(f) is None


def test_cli_dry_run_check_write(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1  # (Dana, 2026-08-13)\n")
    run = lambda *a: subprocess.run([sys.executable, str(REPO / "tools/neo_scrub_comments.py"), *a],
                                    cwd=tmp_path, capture_output=True, text=True)
    assert run(str(f)).returncode == 0 and "(Dana" in f.read_text()      # dry run
    assert run("--check", str(f)).returncode == 1
    assert run("--write", str(f)).returncode == 0
    assert f.read_text() == "x = 1\n"
    assert run("--check", str(f)).returncode == 0


def test_node_modules_skipped(tmp_path):
    d = tmp_path / "node_modules" / "p"
    d.mkdir(parents=True)
    (d / "a.js").write_text("// (Dana, 2026-08-13)\n")
    assert list(scrub.walk([str(tmp_path)])) == []


# ------------------------------------------------------------ gate still bites

def test_gate_fails_when_scrubbed_name_is_reintroduced(tmp_path):
    roster = tmp_path / "roster"
    roster.write_text("person_first: Dana\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    code = tree / "m.py"
    code.write_text('GREETING = "hello Dana"\n')
    allow = tmp_path / "allow.json"
    allow.write_text("[]")
    run = lambda: subprocess.run(
        [sys.executable, str(REPO / "tools/neo_leakcheck.py"), str(tree),
         "--roster", str(roster), "--allowlist", str(allow)],
        cwd=tmp_path, capture_output=True, text=True)
    assert run().returncode == 1                  # a name in code blocks
    code.write_text('GREETING = "hello"\n')
    assert run().returncode == 0


def test_cli_profile_decides_whether_tests_are_scanned(tmp_path):
    """--git-ref scans a tree; a leak inside tests/ is invisible to the artifact
    profile and caught by the source profile (the whole point of the split)."""
    repo = tmp_path / "r"
    (repo / "pkg" / "tests").mkdir(parents=True)
    (repo / "pkg" / "ok.py").write_text("X = 1\n")
    (repo / "pkg" / "tests" / "test_a.py").write_text('NAME = "hello Dana"\n')
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e.x", *a],
                                    cwd=repo, check=True, capture_output=True)
    git("init", "-q"); git("add", "-A"); git("commit", "-qm", "x")
    roster = tmp_path / "roster"; roster.write_text("person_first: Dana\n")
    allow = tmp_path / "allow.json"; allow.write_text("[]")

    def run(profile):
        return subprocess.run(
            [sys.executable, str(REPO / "tools/neo_leakcheck.py"), "--git-ref", "HEAD",
             "--repo", str(repo), "--roster", str(roster), "--allowlist", str(allow),
             "--profile", profile],
            cwd=tmp_path, capture_output=True, text=True)
    assert run("artifact").returncode == 0
    assert run("source").returncode == 1


# ------------------------------------------------- source-only + rewrites

def test_source_profile_drops_previews_and_marketing():
    src = nr.load_excludes(profile="source")
    art = nr.load_excludes(profile="artifact")
    for rel in ("web/src/__preview__/a.ts",
                "web/vite.preview.config.ts", "web/preview-shell.html",
                "neo/web/static/echo-landing/a.css", "neo/web/static/site-x/index.html"):
        assert nr.is_excluded(rel, src), rel
    # load-bearing entry points stay in both the public tree and the artifact
    for rel in ("neo/web/app.py", "neo/channels/voice/server.py", "neo/domain/org_apps.py"):
        assert not nr.is_excluded(rel, src), rel
        assert not nr.is_excluded(rel, art), rel


def test_rewrites_point_the_export_at_main(tmp_path):
    # built from pieces: the export rewrites this very file
    branch = "unify/" + "identity-vault-p0"
    pairs = nr.load_rewrites()
    assert (branch, "main") in pairs
    (tmp_path / "a.py").write_text(f'BRANCH = "{branch}"\n')
    (tmp_path / "b.bin").write_bytes(b"\xff\xfe" + branch.encode())
    res = nr.apply_rewrites(tmp_path, pairs)
    assert res == {"files": 1, "replacements": 1}
    assert (tmp_path / "a.py").read_text() == 'BRANCH = "main"\n'
    assert b"unify" in (tmp_path / "b.bin").read_bytes()


def test_bad_rewrite_line_refused(tmp_path):
    f = tmp_path / "R"
    f.write_text("no-tab-here\n")
    with pytest.raises(nr.ReleaseError):
        nr.load_rewrites(f)
