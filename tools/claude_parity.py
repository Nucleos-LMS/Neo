#!/usr/bin/env python3
"""Which Claude do Neo's SESSIONS actually run — and do the installs agree?

WHY: prod's session worker was on claude-agent-sdk 0.2.131,
whose BUNDLED CLI (site-packages/claude_agent_sdk/_bundled/claude) was
2.1.223 — from August — while `claude --version` on the box said 2.1.269.
Every `npm i -g` and the four-binary cleanup had been upgrading a binary the
sessions never execute: nothing sets ``cli_path``, so the SDK spawns its own
bundled CLI. The version you can SEE on PATH is not the one that runs.

``tools/claude_installs.sh`` already audits the PATH/CLAUDE_BIN installs (the
legacy subprocess path). This covers the half it cannot: the SDK inside each
venv and the CLI bundled within it.

What it reports:
  a) claude-agent-sdk version in the app venv (<home>/.venv), which the
     session worker and the Slack channel run from (if more venvs are listed in
     VENVS they are kept at parity by hand, so a mismatch is drift worth a
     journal line);
  b) the bundled CLI's version in each venv (the Claude every web, email
     and Slack turn actually executes);
  c) /usr/bin/claude for comparison — the number a human sees on the box.

WARN-ONLY, BY DESIGN. This never exits non-zero and never blocks anything:
it is wired into tools/postdeploy_smoke.sh the same way tree_drift is — a
loud journal line is the signal, not a failed deploy. No network required.

Standalone:
    python3 tools/claude_parity.py [--repo /path/to/checkout]
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

# The venvs whose claude-agent-sdk matters: the one app venv, which the
# session worker (every web + email turn) and the Slack channel run from.
VENVS = (".venv",)
BUNDLED_REL = "claude_agent_sdk/_bundled/claude"
PATH_CLAUDE = _env_get("NEO_PATH_CLAUDE", "/usr/bin/claude")

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[0-9A-Za-z.\-]*)?")
_DIST_INFO_RE = re.compile(r"^claude_agent_sdk-(?P<ver>.+)\.dist-info$")


def parse_cli_version(text: str | None) -> str | None:
    """First version-shaped token out of ``claude --version`` output.

    The CLI prints e.g. ``2.1.273 (Claude Code)``; be liberal about what
    surrounds the number and strict about its shape.
    """
    if not text:
        return None
    m = _VERSION_RE.search(text.splitlines()[0].strip() if text.strip() else "")
    return m.group(0) if m else None


def sdk_version_from_dist_info(name: str) -> str | None:
    """``claude_agent_sdk-0.2.153.dist-info`` -> ``0.2.153``."""
    m = _DIST_INFO_RE.match(name)
    return m.group("ver") if m else None


def _site_packages(venv: Path) -> list[Path]:
    return sorted(venv.glob("lib/python*/site-packages"))


def sdk_version(venv: Path) -> str | None:
    """claude-agent-sdk version installed in ``venv``, or None.

    Read from the dist-info directory name (pip's own record), with the
    METADATA ``Version:`` line as fallback — no subprocess, no imports of
    the venv's interpreter.
    """
    for sp in _site_packages(venv):
        for d in sorted(sp.glob("claude_agent_sdk-*.dist-info")):
            ver = sdk_version_from_dist_info(d.name)
            if ver:
                return ver
            meta = d / "METADATA"
            try:
                for line in meta.read_text(errors="replace").splitlines():
                    if line.lower().startswith("version:"):
                        return line.split(":", 1)[1].strip() or None
            except OSError:
                continue
    return None


def bundled_cli_path(venv: Path) -> Path | None:
    for sp in _site_packages(venv):
        p = sp / BUNDLED_REL
        if p.exists():
            return p
    return None


def cli_version(path: Path | str, timeout: int = 60) -> str | None:
    """Run ``<path> --version`` and parse it. None when unusable."""
    p = Path(path)
    if not p.exists() or not os.access(p, os.X_OK):
        return None
    try:
        r = subprocess.run([str(p), "--version"], capture_output=True,
                           text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_cli_version(r.stdout or r.stderr)


def gather(repo: Path, run=cli_version) -> dict:
    """Collect versions into a plain dict (``run`` injectable for tests)."""
    info: dict = {"venvs": {}, "path_claude_bin": PATH_CLAUDE,
                  "path_claude": run(PATH_CLAUDE)}
    for rel in VENVS:
        venv = repo / rel
        bundled = bundled_cli_path(venv) if venv.is_dir() else None
        info["venvs"][rel] = {
            "exists": venv.is_dir(),
            "sdk": sdk_version(venv) if venv.is_dir() else None,
            "bundled_path": str(bundled) if bundled else None,
            "bundled": run(bundled) if bundled else None,
        }
    return info


def assess(info: dict) -> tuple[list[str], list[str]]:
    """(warnings, notes) a human should see. Pure — fed by gather() or a test.

    Warnings are drift that bit us before; notes are context that stops the
    misread (trusting the PATH binary's number).
    """
    warnings: list[str] = []
    notes: list[str] = []
    venvs = info.get("venvs", {})
    present = {rel: v for rel, v in venvs.items() if v.get("exists")}

    for rel, v in venvs.items():
        if not v.get("exists"):
            notes.append(f"{rel} not present on this checkout — skipped")
        elif not v.get("sdk"):
            warnings.append(f"claude-agent-sdk is NOT installed in {rel} — "
                            "sessions spawned from it cannot run")
        elif not v.get("bundled"):
            warnings.append(
                f"{rel}: bundled CLI missing or unreadable "
                f"({v.get('bundled_path') or 'no _bundled/claude found'}) — "
                "the SDK cannot spawn sessions without it")

    sdks = {rel: v["sdk"] for rel, v in present.items() if v.get("sdk")}
    if len(set(sdks.values())) > 1:
        pairs = ", ".join(f"{rel}={ver}" for rel, ver in sorted(sdks.items()))
        warnings.append(
            f"claude-agent-sdk versions DISAGREE across venvs ({pairs}) — "
            "they are kept at parity by hand; pip install the same "
            "version in each, then restart the session worker and the Slack channel")

    bundleds = {rel: v["bundled"] for rel, v in present.items() if v.get("bundled")}
    if len(set(bundleds.values())) > 1:
        pairs = ", ".join(f"{rel}={ver}" for rel, ver in sorted(bundleds.items()))
        warnings.append(f"bundled CLI versions DISAGREE across venvs ({pairs})")

    path_ver = info.get("path_claude")
    session_ver = next(iter(bundleds.values()), None)
    if path_ver and session_ver and path_ver != session_ver:
        notes.append(
            f"{info.get('path_claude_bin', PATH_CLAUDE)} is {path_ver} but the "
            f"sessions run the BUNDLED CLI at {session_ver} — `claude "
            "--version` on this box does not describe what Neo executes; "
            "to move the sessions' Claude, upgrade claude-agent-sdk in the "
            "venvs (see CLAUDE.md), not the global binary")
    elif not path_ver:
        notes.append(f"{info.get('path_claude_bin', PATH_CLAUDE)} missing or "
                     "unreadable (only matters for the legacy CLI path)")
    return warnings, notes


def render(info: dict) -> list[str]:
    lines = ["claude SDK/CLI parity (what the sessions actually run):"]
    for rel, v in info.get("venvs", {}).items():
        if not v.get("exists"):
            lines.append(f"  {rel:<18} (absent)")
            continue
        lines.append(
            f"  {rel:<18} claude-agent-sdk {v.get('sdk') or '?':<10} "
            f"bundled CLI {v.get('bundled') or 'unreadable'}")
    lines.append(
        f"  {info.get('path_claude_bin', PATH_CLAUDE):<18} "
        f"{info.get('path_claude') or 'unreadable':<10} "
        "(PATH binary — legacy subprocess path only)")
    return lines


def main(argv: list[str] | None = None) -> int:
    """Always returns 0 — warn-only is the contract (see module docstring)."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    default_repo = _env_get("NEO_HOME") or str(
        Path(__file__).resolve().parent.parent)
    ap.add_argument("--repo", default=default_repo,
                    help="checkout whose venvs to inspect (default: this one)")
    args = ap.parse_args(argv)
    try:
        info = gather(Path(args.repo))
        for line in render(info):
            print(line)
        warnings, notes = assess(info)
        for n in notes:
            print(f"claude_parity: note — {n}")
        for w in warnings:
            print(f"claude_parity: WARNING — {w}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — warn-only: never crash a deploy
        print(f"claude_parity: WARNING — check itself failed: {e}",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
