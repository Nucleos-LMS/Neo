"""Tests for tools/release_qa.py — the release-qa gate runner.

The runner is the single entry that CI calls before letting a PR merge
to master. It reads tools/RELEASE_QA.md, runs each row's pytest fixture,
and exits non-zero on any red required row. These tests pin:

  1. The markdown parser handles every row shape in the shipped
     checklist (the gap matrix in the HTML comment must NOT be parsed
     as rows; status column is normalized to lowercase).
  2. The runner returns exit-1 when a required row fails red.
  3. PREFLIGHT_BYPASS=1 turns red rows into exit-0 BUT appends a
     bypass-log entry so the next run surfaces it (audit trail).
  4. The compact summary line matches the ticket's example format
     (`8/9 voice · 12/12 slack · ... · OVERALL`).
  5. The runner is hermetic — no live network call when token/channel
     env vars are unset.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "tools" / "release_qa.py"


def _shipped_checklist() -> Path:
    """Path to the real RELEASE_QA.md in the repo."""
    return REPO / "tools" / "RELEASE_QA.md"


# ---------------------------------------------------------------------------
# 1. Parser
# ---------------------------------------------------------------------------


def _import_runner():
    """Import release_qa.py as a module (not via subprocess)."""
    sys.path.insert(0, str(REPO / "tools"))
    import importlib
    import release_qa as mod
    return importlib.reload(mod)


def test_parser_skips_html_comment_gap_matrix():
    """The gap matrix inside the file header's `<!-- ... -->` block has
    table rows that LOOK like checklist rows. If the parser doesn't
    strip the comment, the gate runs against fake "Layer / Have / Gap"
    rows and reports nonsense."""
    mod = _import_runner()
    rows = mod.parse_checklist(_shipped_checklist())
    fixtures = {r.fixture for r in rows}
    # If the gap matrix leaked through, we'd see strings like "yes" /
    # "NOW" in the fixture column.
    assert "yes" not in fixtures
    assert "NOW" not in fixtures
    # Sanity: parser actually found rows in every section.
    sections = {r.section for r in rows}
    for required in (
        "Voice scenarios", "Slack DM scenarios", "Triage",
        "Integrations", "Cross-surface", "Security",
    ):
        assert required in sections, (
            f"section {required!r} missing from parse; got sections={sections}"
        )


def test_parser_normalizes_status_lowercase():
    """Status column may be "Required" / "required" / "REQUIRED";
    runner compares against lowercase, so the parser must normalize."""
    mod = _import_runner()
    rows = mod.parse_checklist(_shipped_checklist())
    for r in rows:
        assert r.status in {"required", "skip"}, (
            f"row {r.scenario!r} status {r.status!r} not in {{required, skip}}; "
            "the parser must normalize to lowercase"
        )


def test_parser_strips_each_required_row_into_fixture_tuple():
    """Every `required` row must have `component::pytest_target` shape
    in its fixture column (component is voice or neo)."""
    mod = _import_runner()
    rows = mod.parse_checklist(_shipped_checklist())
    for r in rows:
        if r.status != "required":
            continue
        assert r.component in {"voice", "neo"}, (
            f"row {r.scenario!r} unknown component {r.component!r}"
        )
        assert r.pytest_target.startswith("tests/"), (
            f"row {r.scenario!r} pytest_target {r.pytest_target!r} must start "
            "with tests/ (paths are relative to the component dir)"
        )


# ---------------------------------------------------------------------------
# 2. Runner exit codes via a tiny synthetic checklist
# ---------------------------------------------------------------------------


def _make_checklist(tmp_path: Path, rows: list[dict]) -> Path:
    """Write a minimal RELEASE_QA.md with the given rows.

    Each row dict needs: section, scenario, expected, fixture, status.
    Multiple rows can share a section.
    """
    by_section: dict[str, list[dict]] = {}
    for r in rows:
        by_section.setdefault(r["section"], []).append(r)
    lines = ["# Release QA Checklist", ""]
    for section, rs in by_section.items():
        lines += [
            f"## {section}",
            "",
            "| Scenario | Expected behavior | Fixture | Status |",
            "|---|---|---|---|",
        ]
        for r in rs:
            lines.append(
                f"| {r['scenario']} | {r['expected']} | {r['fixture']} | {r['status']} |"
            )
        lines.append("")
    p = tmp_path / "checklist.md"
    p.write_text("\n".join(lines))
    return p


def _make_dummy_pytest_target(
    tmp_path: Path, *, name: str, pass_test: bool,
) -> Path:
    """Build a self-contained pytest module so we can drive the runner
    without depending on the shipped test corpus.

    The returned dir is laid out so `cwd=<dir>` + target=`tests/<name>.py::test_x`
    works for pytest."""
    comp = tmp_path / "fake-component"
    (comp / "tests").mkdir(parents=True, exist_ok=True)
    body = (
        "def test_dummy():\n"
        f"    assert {'True' if pass_test else 'False'}\n"
    )
    (comp / "tests" / f"{name}.py").write_text(body)
    return comp


def _run_runner(*, checklist: Path, env_overrides: dict[str, str] | None = None,
                extra_args: list[str] | None = None,
                voice_dir: Path | None = None,
                neo_dir: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["RELEASE_QA_CHECKLIST"] = str(checklist)
    if voice_dir:
        env["RELEASE_QA_VOICE_DIR"] = str(voice_dir)
    if neo_dir:
        env["RELEASE_QA_NEO_DIR"] = str(neo_dir)
    if env_overrides:
        env.update(env_overrides)
    cmd = [sys.executable, str(RUNNER)]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)


def test_runner_returns_zero_on_all_green(tmp_path):
    comp_dir = _make_dummy_pytest_target(tmp_path, name="t_green", pass_test=True)
    checklist = _make_checklist(tmp_path, [
        {
            "section": "Voice scenarios",
            "scenario": "synthetic green",
            "expected": "passes",
            "fixture": "voice::tests/t_green.py::test_dummy",
            "status": "required",
        },
    ])
    r = _run_runner(checklist=checklist, voice_dir=comp_dir)
    assert r.returncode == 0, (
        f"all-green run must exit 0; got rc={r.returncode}\n"
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    )
    assert "PASS" in r.stdout
    assert "1/1 OVERALL" in r.stdout


def test_runner_returns_one_on_red_row(tmp_path):
    comp_dir = _make_dummy_pytest_target(tmp_path, name="t_red", pass_test=False)
    checklist = _make_checklist(tmp_path, [
        {
            "section": "Voice scenarios",
            "scenario": "synthetic red",
            "expected": "fails",
            "fixture": "voice::tests/t_red.py::test_dummy",
            "status": "required",
        },
    ])
    r = _run_runner(checklist=checklist, voice_dir=comp_dir)
    assert r.returncode == 1, (
        f"red row must exit 1; got rc={r.returncode}\n"
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    )
    assert "FAIL" in r.stdout


def test_skip_rows_do_not_block_gate(tmp_path):
    """A row marked `skip` must NOT be invoked AND must NOT block the
    gate. It still appears in the summary as a documented gap."""
    comp_dir = _make_dummy_pytest_target(tmp_path, name="t_green", pass_test=True)
    # The skip row's fixture references a path that does NOT exist —
    # so if the runner accidentally ran it, the test would fail.
    checklist = _make_checklist(tmp_path, [
        {
            "section": "Voice scenarios",
            "scenario": "real row",
            "expected": "passes",
            "fixture": "voice::tests/t_green.py::test_dummy",
            "status": "required",
        },
        {
            "section": "Voice scenarios",
            "scenario": "future gap",
            "expected": "documented",
            "fixture": "voice::tests/this_path_does_not_exist.py::test_x",
            "status": "skip",
        },
    ])
    r = _run_runner(checklist=checklist, voice_dir=comp_dir)
    assert r.returncode == 0, (
        f"skip rows must not block; got rc={r.returncode}\n"
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    )
    assert "skip" in r.stdout
    assert "future gap" in r.stdout


def test_preflight_bypass_returns_zero_and_logs_audit(tmp_path):
    comp_dir = _make_dummy_pytest_target(tmp_path, name="t_red", pass_test=False)
    checklist = _make_checklist(tmp_path, [
        {
            "section": "Voice scenarios",
            "scenario": "synthetic red",
            "expected": "fails",
            "fixture": "voice::tests/t_red.py::test_dummy",
            "status": "required",
        },
    ])
    bypass_log = tmp_path / ".bypass.log"
    r = _run_runner(
        checklist=checklist, voice_dir=comp_dir,
        env_overrides={
            "PREFLIGHT_BYPASS": "1",
            "RELEASE_QA_BYPASS_LOG": str(bypass_log),
        },
    )
    assert r.returncode == 0, (
        f"PREFLIGHT_BYPASS=1 must convert exit-1 -> exit-0 (with audit "
        f"trail); got rc={r.returncode}\nstdout:\n{r.stdout}"
    )
    assert bypass_log.exists(), (
        "PREFLIGHT_BYPASS must append the failure to the bypass log so "
        "the next release-qa run surfaces it as a yellow warning"
    )
    entries = [
        json.loads(line)
        for line in bypass_log.read_text().splitlines() if line.strip()
    ]
    assert entries, "bypass log must have at least one entry"
    assert entries[0]["fixture"] == "voice::tests/t_red.py::test_dummy"
    assert entries[0]["section"] == "Voice scenarios"


def test_compact_summary_matches_ticket_example_shape(tmp_path):
    """Ticket example: `8/12 voice · 12/12 slack · 4/4 cross-surface · 22/24 OVERALL`.
    The compact line must include each section's counts and an OVERALL
    tally separated by " · ".
    """
    comp_dir = _make_dummy_pytest_target(tmp_path, name="t_green", pass_test=True)
    checklist = _make_checklist(tmp_path, [
        {
            "section": "Voice scenarios",
            "scenario": "v1",
            "expected": "ok",
            "fixture": "voice::tests/t_green.py::test_dummy",
            "status": "required",
        },
        {
            "section": "Slack DM scenarios",
            "scenario": "s1",
            "expected": "ok",
            "fixture": "voice::tests/t_green.py::test_dummy",
            "status": "required",
        },
    ])
    r = _run_runner(checklist=checklist, voice_dir=comp_dir)
    assert r.returncode == 0
    # The format is "<p>/<t> <section_first_word>" joined by " · " with
    # OVERALL last.
    assert "1/1 voice" in r.stdout, r.stdout
    assert "1/1 slack" in r.stdout, r.stdout
    assert "2/2 OVERALL" in r.stdout, r.stdout
    assert " · " in r.stdout


def test_runner_hermetic_no_slack_post_when_env_unset(tmp_path, monkeypatch):
    """If SLACK_BOT_TOKEN / NEO_QA_CHANNEL are unset, post_to_slack
    must short-circuit. Pin that as a direct unit test on the function
    (defense in depth on top of the integration test above)."""
    mod = _import_runner()
    # No credentials = no post.
    assert mod.post_to_slack(text="x", channel="", token="anything") is False
    assert mod.post_to_slack(text="x", channel="C123", token="") is False


def test_runner_returns_2_when_checklist_missing(tmp_path):
    """A typo'd checklist path must fail fast with a clear exit code so
    CI doesn't confuse "missing checklist" with "all-green"."""
    r = _run_runner(checklist=tmp_path / "does_not_exist.md")
    assert r.returncode == 2, (
        f"missing checklist must exit 2; got rc={r.returncode}\n"
        f"stderr:\n{r.stderr}"
    )
    assert "not found" in r.stderr or "no such file" in r.stderr.lower()


# ---------------------------------------------------------------------------
# 3. Shipped-checklist dry-run smoke
# ---------------------------------------------------------------------------


def test_every_required_fixture_in_shipped_checklist_resolves():
    """Wiring audit (acceptance criterion #5): every `required` row in
    the shipped RELEASE_QA.md must point at a fixture that actually
    exists. If a future change renames or deletes a referenced test,
    this audit fails red BEFORE the runner attempts to invoke it.

    This is the release-qa analog of test_wiring.py::test_every_wiring_row_resolves —
    a row whose pytest target is stale would otherwise look like a red
    test result (worse signal than a hard parse failure).
    """
    mod = _import_runner()
    rows = mod.parse_checklist(_shipped_checklist())
    broken: list[str] = []
    for r in rows:
        if r.status != "required":
            continue
        cwd = mod._component_cwd(r.component)
        # `pytest_target` is e.g.
        #   tests/integration/foo.py::test_bar                (free function)
        #   tests/foo.py::TestClass::test_bar                  (method)
        # We split off the file path and check the leaf test-function name
        # exists somewhere in the file — pytest itself accepts the full
        # `path::Class::method` triple, so we only need to verify the leaf.
        path_part, _, tail = r.pytest_target.partition("::")
        leaf_test_name = tail.rsplit("::", 1)[-1] if tail else ""
        target_path = cwd / path_part
        if not target_path.exists():
            broken.append(
                f"{r.section} :: {r.scenario} -> file missing: {target_path}"
            )
            continue
        if leaf_test_name:
            src = target_path.read_text(encoding="utf-8")
            needle = f"def {leaf_test_name}"
            if needle not in src:
                broken.append(
                    f"{r.section} :: {r.scenario} -> {target_path.name} "
                    f"has no `{needle}(...)`"
                )
    assert not broken, (
        "release-qa checklist references fixtures that no longer exist:\n  "
        + "\n  ".join(broken)
    )


def test_shipped_checklist_dry_run_parses_clean():
    """The actual RELEASE_QA.md in the repo must parse without errors
    and report a non-zero count of required rows. This is the canary
    for "someone edited the markdown but broke its shape."""
    r = subprocess.run(
        [sys.executable, str(RUNNER), "--dry-run"],
        capture_output=True, text=True, env=dict(os.environ), timeout=15,
    )
    assert r.returncode == 0, (
        f"dry-run on shipped checklist must succeed; rc={r.returncode}\n"
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    )
    assert "Voice scenarios" in r.stdout
    assert "Slack DM scenarios" in r.stdout
    assert "OVERALL" in r.stdout
