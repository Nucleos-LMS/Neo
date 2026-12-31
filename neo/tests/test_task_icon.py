"""The thread icon comes from the TITLE, knows proper nouns, and reads whole words.

A thread named "Apple Developer Application Status" once wore a 🚀 instead of
the apple. Three separate defects can produce that, and each is asserted here by
RUNNING the real picker rather than reading it:

  1. the table held no proper nouns at all, so the title matched nothing;
  2. the summary (and, in the chat header, 40 message bodies) was scored
     alongside the title, so the icon tracked the latest turn (a promotion,
     hence 🚀);
  3. keywords anchored only the FRONT of the word (/\\bcar/), so "card"
     scored as 'car' and a thread about draft cards showed 🚗.

The module is TypeScript, so it is mechanically stripped to JS by the table
below and executed under node. The table is exact on purpose: change a
signature and this test fails telling you to update it, which is a better
failure than silently testing nothing.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parents[2] / "web" / "src" / "lib"
       / "taskIcon.ts")

# TS declaration -> its JS equivalent. Exact strings; every one must be found.
_STRIP = [
    ("const ENTITIES: { icon: string; keywords: string[] }[] = [",
     "const ENTITIES = ["),
    ("const RULES: { icon: string; keywords: string[] }[] = [",
     "const RULES = ["),
    ("function hash(s: string): number {", "function hash(s) {"),
    ("function escapeRe(s: string): string {", "function escapeRe(s) {"),
    ("function scoreRule(text: string, keywords: string[]): "
     "{ count: number; pos: number } {", "function scoreRule(text, keywords) {"),
    ("export type TaskCategory = 'drafts' | 'meetings' | null", ""),
    ("export function taskCategory(...parts: (string | null | undefined)[]): "
     "TaskCategory {", "export function taskCategory(...parts) {"),
    ("function bestFor(text: string): string | null {", "function bestFor(text) {"),
    ("  let bestIcon: string | null = null", "  let bestIcon = null"),
    ("  const tiers: { rules: { icon: string; keywords: string[] }[]; "
     "weight: number }[] = [", "  const tiers = ["),
    ("export function taskIcon(...parts: (string | null | undefined)[]): "
     "string {", "export function taskIcon(...parts) {"),
]

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not SRC.exists(),
    reason="node (or web/src/lib/taskIcon.ts) not available",
)


def _as_js() -> str:
    src = SRC.read_text()
    for ts, js in _STRIP:
        assert ts in src, (
            f"taskIcon.ts no longer contains {ts!r} — update _STRIP in this "
            "test so the module still transpiles, rather than letting the "
            "assertions quietly stop running"
        )
        src = src.replace(ts, js)
    left = re.findall(r":\s*(?:string|number|boolean|TaskCategory)\b", src)
    assert not left, f"{len(left)} type annotations survived the strip: {left[:4]}"
    return src


def _icons(cases: list[list[object]]) -> list[str]:
    """Run the real picker over `cases` ([[title, rest...], ...]) under node."""
    with tempfile.TemporaryDirectory() as td:
        mod = Path(td) / "taskIcon.mjs"
        mod.write_text(_as_js())
        probe = (
            f"import('file://{mod}').then(m => {{"
            f"  const cases = {json.dumps(cases)};"
            "   console.log(JSON.stringify(cases.map(c => m.taskIcon(...c))));"
            "}).catch(e => { console.error(String(e)); process.exit(3) })"
        )
        out = subprocess.run(["node", "-e", probe], capture_output=True,
                             text=True, timeout=60)
        assert out.returncode == 0, f"node failed: {out.stderr.strip()[:400]}"
        return json.loads(out.stdout.strip().splitlines()[-1])


def _cats(cases: list[list[object]]) -> list[object]:
    with tempfile.TemporaryDirectory() as td:
        mod = Path(td) / "taskIcon.mjs"
        mod.write_text(_as_js())
        probe = (
            f"import('file://{mod}').then(m => {{"
            f"  const cases = {json.dumps(cases)};"
            "   console.log(JSON.stringify(cases.map(c => m.taskCategory(...c))));"
            "}).catch(e => { console.error(String(e)); process.exit(3) })"
        )
        out = subprocess.run(["node", "-e", probe], capture_output=True,
                             text=True, timeout=60)
        assert out.returncode == 0, f"node failed: {out.stderr.strip()[:400]}"
        return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_apple_thread_gets_the_apple():
    """A title naming Apple, with a stored summary about something else."""
    summary = ("Approving a shipping branch twice wrote a red refusal for a "
               "commit that had shipped; fix pushed, gate green")
    got = _icons([
        ["Apple Developer Application Status", summary],
        ["Apple Developer Enrollment 12", summary],
    ])
    assert got == ["🍎", "🍎"], (
        "a thread named for Apple must show Apple, whatever the last turn "
        f"happened to be about — got {got}"
    )


def test_a_card_is_not_a_car():
    """Front-only anchoring made 'car' match "card"; both ends are required."""
    assert _icons([["Card Footer Crushes Prose"]])[0] != "🚗"
    assert _icons([["The approve cards are clipped"]])[0] != "🚗"
    # ...without losing the keyword itself, or the stemming it needs.
    assert _icons([["Car registration renewal"]])[0] == "🚗"
    assert _icons([["Oil changes for the cars"]])[0] == "🚗"


def test_the_title_decides_and_the_rest_is_only_a_fallback():
    got = _icons([
        # title names a theme, summary names a different one -> title wins
        ["Q3 pricing for the renewal", "fix the failing deploy first"],
        # title names nothing -> the rest is consulted rather than hashed
        ["Thread 9f2a1c", "draft a reply to this email from my inbox"],
    ])
    assert got[0] == "💰", f"the sticky title must outrank the summary, got {got[0]}"
    assert got[1] == "✉️", f"an empty title must fall through to context, got {got[1]}"


def test_a_proper_noun_counts_double_but_does_not_always_win():
    """Weighted, not absolute: a text genuinely full of a theme still wins."""
    assert _icons([["Slack bot"]])[0] == "💬"
    assert _icons([["Slack invoice, payment and billing"]])[0] == "💰"


def test_the_home_tiles_still_classify_drafts_and_meetings():
    """taskCategory rides on taskIcon, so the stat-tile filters move with it."""
    assert _cats([
        ["Reply to Jamie Example"],
        ["Reschedule the Acme meeting"],
        ["Apple Developer Application Status"],
    ]) == ["drafts", "meetings", None]


def test_an_unmatched_title_is_stable_not_random():
    once = _icons([["Acme account provisioning"]])[0]
    twice = _icons([["Acme account provisioning"]])[0]
    assert once == twice and once
