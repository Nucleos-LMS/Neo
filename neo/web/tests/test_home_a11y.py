"""Accessibility gate for Home v2 Phase 3 (spec §5 tokens + §9 a11y).

Two halves: the WCAG AA contrast maths over the colour tokens, and a markup
gate over HomePage.tsx for the semantics the review flagged (real buttons,
aria-expanded, a live region, an opaque sticky header, a visible focus ring).

The UX review measured white
on #22C1DD at 2.16:1 and proposed a single `--color-on-accent`. Measuring the
whole palette showed a single value cannot work: #062430 clears 4.5:1 on the
light/saturated fills (cyan, green, amber, orange) but FAILS on the dark ones
(#E11D48 red 3.43, #7C3AED purple 2.83, #007891 echo-deep 3.14), where white
is the passing choice. So the label token is per family AND per theme.

Deliberately Python, not JS: `web` has no test runner at all (no
vitest, no testing-library, no axe, zero *.test.tsx), and standing one up is
a separate piece of work. Contrast is arithmetic over two text files, so it
needs no DOM, and the markup half is checking that specific attributes exist
in the source, which is exactly a text assertion. Run with
ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_TOKENS = _REPO / "web" / "src" / "styles" / "tokens.css"
_TW = _REPO / "web" / "tailwind.config.js"
_SRC = _REPO / "web" / "src"

# Solid accent fills that carry a label. `bg-<fam>` must be paired with
# `text-on-<fam>`, never `text-white` / `text-paper`.
FAMILIES = [
    "echo-deep", "blue", "echo", "red", "teal",
    "green", "amber", "purple", "molten", "orange",
]

AA_NORMAL = 4.5


# ---------------------------------------------------------------------------
# contrast maths (WCAG 2.x relative luminance)
# ---------------------------------------------------------------------------


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    channels = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = channels
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def test_contrast_helper_matches_known_values():
    """Guard the guard — a broken formula would pass everything."""
    assert contrast("#FFFFFF", "#000000") == pytest.approx(21.0, abs=0.01)
    assert contrast("#FFFFFF", "#FFFFFF") == pytest.approx(1.0, abs=0.001)
    # The review's headline measurement.
    assert contrast("#22C1DD", "#FFFFFF") == pytest.approx(2.16, abs=0.02)


# ---------------------------------------------------------------------------
# token parsing
# ---------------------------------------------------------------------------

_DECL = re.compile(r"(--color-[a-z0-9-]+)\s*:\s*(#[0-9A-Fa-f]{3,6})\s*;")


def _block(css: str, start_marker: str) -> str:
    """The text of the brace-balanced block that begins at `start_marker`."""
    i = css.index(start_marker)
    depth, j = 0, css.index("{", i)
    for k in range(j, len(css)):
        if css[k] == "{":
            depth += 1
        elif css[k] == "}":
            depth -= 1
            if depth == 0:
                return css[j:k]
    raise AssertionError(f"unbalanced block for {start_marker!r}")


def _decls(block: str) -> dict[str, str]:
    return {m.group(1): m.group(2).upper() for m in _DECL.finditer(block)}


@pytest.fixture(scope="module")
def themes() -> dict[str, dict[str, str]]:
    css = _TOKENS.read_text()
    light = _decls(_block(css, ":root {"))
    media = _decls(_block(css, "@media (prefers-color-scheme: dark)"))
    attr = _decls(_block(css, ':root[data-theme="dark"]'))
    # Dark blocks are overrides layered on the light base.
    dark_sys = {**light, **media}
    dark_explicit = {**light, **attr}
    return {
        "light": light,
        "dark (system)": dark_sys,
        "dark (data-theme)": dark_explicit,
        "_media": media,
        "_attr": attr,
    }


# ---------------------------------------------------------------------------
# 1. every label/fill pair clears AA, in every theme
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", FAMILIES)
def test_on_accent_label_clears_aa_in_every_theme(themes, family):
    for theme in ("light", "dark (system)", "dark (data-theme)"):
        t = themes[theme]
        fill, label = t.get(f"--color-{family}"), t.get(f"--color-on-{family}")
        assert fill, f"--color-{family} missing in {theme}"
        assert label, f"--color-on-{family} missing in {theme}"
        ratio = contrast(fill, label)
        assert ratio >= AA_NORMAL, (
            f"{theme}: text {label} on bg-{family} {fill} is {ratio:.2f}:1, "
            f"below AA {AA_NORMAL}:1"
        )


def test_white_on_accent_is_still_a_failure_somewhere(themes):
    """The bug this suite exists for must remain detectable. If every fill
    ever clears AA against plain white, these tokens are dead weight and the
    call-site rule below should be revisited rather than silently kept."""
    failures = [
        (theme, fam)
        for theme in ("light", "dark (system)")
        for fam in FAMILIES
        if contrast(themes[theme][f"--color-{fam}"], "#FFFFFF") < AA_NORMAL
    ]
    assert failures, "no fill fails against white — re-evaluate this suite"


def test_dark_blocks_do_not_drift_apart(themes):
    """The two dark triggers (system preference and the explicit data-theme
    switch) must define the SAME on-* values, or the theme toggle silently
    changes contrast."""
    media = {k: v for k, v in themes["_media"].items() if k.startswith("--color-on-")}
    attr = {k: v for k, v in themes["_attr"].items() if k.startswith("--color-on-")}
    assert media == attr


# ---------------------------------------------------------------------------
# 2. the tailwind bridge exists for every token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", FAMILIES)
def test_tailwind_exposes_the_on_accent_utility(family):
    tw = _TW.read_text()
    assert re.search(
        rf"""['"]on-{re.escape(family)}['"]\s*:\s*['"]var\(--color-on-{re.escape(family)}\)['"]""",
        tw,
    ), f"tailwind.config.js has no 'on-{family}' -> var(--color-on-{family}) mapping"


# ---------------------------------------------------------------------------
# 3. no call site puts a non-theme-aware label on a filled accent
# ---------------------------------------------------------------------------

# `bg-blue/10` (a tint) is NOT a solid fill and is excluded.
_BG = re.compile(r"\bbg-(" + "|".join(FAMILIES) + r")(?![\w/-])")
_LABEL = re.compile(r"\btext-(white|paper)\b")
# Only string literals separate independent class runs — `text-[13px]` and
# `hover:brightness-110` have to stay inside one run.
_RUNS = re.compile(r"[\'\"`{}]")


def test_no_hardcoded_label_on_a_filled_accent():
    offenders = []
    for path in sorted(_SRC.rglob("*.tsx")):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            for run in _RUNS.split(line):
                m = _BG.search(run)
                if m and _LABEL.search(run):
                    offenders.append(
                        f"{path.relative_to(_REPO)}:{lineno} "
                        f"bg-{m.group(1)} + {_LABEL.search(run).group(0)}"
                    )
    assert not offenders, (
        "filled accents must use their own text-on-<family> label "
        "(text-white is not theme-aware):\n  " + "\n  ".join(offenders)
    )


def test_the_call_site_rule_actually_has_teeth():
    """A regex that matches nothing would make the test above vacuous."""
    sample = "rounded-pill bg-blue px-3 text-[13px] font-semibold text-white"
    m = _BG.search(sample)
    assert m and m.group(1) == "blue"
    assert _LABEL.search(sample)
    # …and a tinted fill is correctly ignored.
    assert not _BG.search("bg-blue/10 text-white")


# ---------------------------------------------------------------------------
# 4. the focus ring is defined, global, and visible against what's behind it
# ---------------------------------------------------------------------------

_INDEX_CSS = _SRC / "styles" / "index.css"
AA_NON_TEXT = 3.0  # WCAG 1.4.11 for a focus indicator


def test_a_global_focus_visible_rule_exists():
    css = _INDEX_CSS.read_text()
    rule = re.search(
        r":where\(([^)]*)\):focus-visible\s*\{([^}]*)\}", css
    )
    assert rule, "no global :focus-visible rule in index.css"
    targets, body = rule.group(1), rule.group(2)
    # :where() keeps it at zero specificity so the ~56 controls that ship
    # their own `focus-visible:ring-2` are not double-ringed.
    for tag in ("button", "input", "select", "textarea", "a[href]"):
        assert tag in targets, f"{tag} not covered by the global focus ring"
    assert "var(--color-focus-ring)" in body, "focus ring must use the token"
    assert "outline" in body


@pytest.mark.parametrize("behind", ["--color-canvas", "--color-surface"])
def test_focus_ring_is_visible_against_the_page(themes, behind):
    for theme in ("light", "dark (system)", "dark (data-theme)"):
        t = themes[theme]
        ring, bg = t.get("--color-focus-ring"), t.get(behind)
        assert ring, f"--color-focus-ring missing in {theme}"
        ratio = contrast(ring, bg)
        assert ratio >= AA_NON_TEXT, (
            f"{theme}: focus ring {ring} on {behind} {bg} is {ratio:.2f}:1, "
            f"below {AA_NON_TEXT}:1"
        )


# ---------------------------------------------------------------------------
# 5. HomePage markup semantics
# ---------------------------------------------------------------------------

_HOME = _SRC / "pages" / "HomePage.tsx"

# Home is no longer one file: panels extracted out of HomePage.tsx live in
# pages/home/. Every markup rule below has to read the SURFACE, not the file
# — the alternative is that moving a panel silently retires its own
# accessibility test, which is exactly what happened the first time
# two panels moved (two of these went green by losing
# their subject matter).
_HOME_DIR = _SRC / "pages" / "home"


def _home_sources() -> list[Path]:
    return [_HOME, *sorted(_HOME_DIR.glob("*.tsx"))]


def _home_code() -> str:
    return "\n".join(_code(p) for p in _home_sources())

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.M)


def _code(path: Path) -> str:
    """Source with comments stripped — a rule that a comment can satisfy is
    not a rule."""
    return _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub("", path.read_text()))


def test_no_fake_buttons_on_home():
    """role="button" spans are not keyboard-operable: no Enter/Space, no
    disabled state, no focus. Three of the four were also nested INSIDE a
    real <button>, so they could not simply be relabelled — the rows had to
    become [toggle button][action button] siblings."""
    offenders = [
        f"{path.relative_to(_REPO)}:{n}"
        for path in _home_sources()
        for n, line in enumerate(_code(path).splitlines(), 1)
        if 'role="button"' in line
    ]
    assert not offenders, "fake buttons left on Home: " + ", ".join(offenders)


def test_the_comment_stripper_has_teeth(tmp_path):
    """The rules above read comment-stripped source. If the stripper ate the
    real code, or left comments in, every markup test goes vacuous."""
    f = tmp_path / "sample.tsx"
    f.write_text(
        '{/* the old role="button" span */}\n'
        '// role="button"\n'
        '<span role="button" />\n'
    )
    code = _code(f)
    assert code.count('role="button"') == 1, code
    assert "<span" in code


def _nested_button_lines(code: str) -> list[int]:
    depth, offenders = 0, []
    for n, line in enumerate(code.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("<button"):
            depth += 1
            if depth > 1:
                offenders.append(n)
        elif stripped.startswith("</button>"):
            depth = max(0, depth - 1)
    return offenders


def test_no_nested_buttons_on_home():
    """A <button> inside a <button> is invalid HTML — the parser closes the
    outer one early and the row splits apart, breaking BOTH controls. This
    is why the fix was a restructure, not a tag swap. Nothing nests one
    today; this keeps the obvious "just change the tag" regression out."""
    offenders = {
        path.name: _nested_button_lines(_code(path))
        for path in _home_sources()
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, f"nested <button> on Home: {offenders}"


def test_the_nested_button_rule_has_teeth():
    """It passes on the pre-fix file too (those were spans), so prove it
    reacts to the thing it is actually guarding against."""
    assert _nested_button_lines(
        "<button\n  onClick={x}\n>\n  <button\n  >\n  </button>\n</button>\n"
    ) == [4]
    assert _nested_button_lines("<button\n</button>\n<button\n</button>\n") == []


def test_collapsible_rows_announce_their_state():
    """Every expand/collapse toggle needs aria-expanded, or a screen reader
    reads it as a plain button and never says 'expanded'."""
    code = _home_code()
    assert code.count("aria-expanded=") >= 2, (
        "the inbox / meeting rows each need aria-expanded"
    )


def test_undo_banners_have_a_mounted_live_region():
    """Archiving removes a row silently. The announcement has to
    live in a region that is ALREADY in the DOM — a region mounted in the
    same tick as its text is not reliably announced."""
    code = _home_code()
    regions = re.findall(r'role="status"\s+aria-live="polite"', code)
    assert regions, "archive needs a live region"
    # …and they must not be inside the `{undoState && (` conditional.
    for m in re.finditer(r'role="status"', code):
        before = code[:m.start()].rsplit("\n", 3)[0]
        assert not before.rstrip().endswith("{undoState && ("), (
            "live region is conditionally mounted — it will not announce"
        )


def test_sticky_header_is_opaque():
    """A translucent sticky bar lets the scrolling page show through the
    title wherever backdrop-filter is unsupported or disabled.

    Home no longer owns its header: every screen renders components/TopBar
    (test_top_bar_is_shared.py), so the bar's surface is pinned
    there. Its control row sits on .glass-slab-top — a 70% tint of the
    opaque --glass-strong — not on a bg-canvas/NN utility, and the blur is
    the Tasks/Apps frost, applied by class, with a solid strip
    under the OS status bar."""
    code = _home_code()
    assert not any("<header" in l and "sticky" in l for l in code.splitlines()), (
        "Home opened its own sticky <header> again — it must render <TopBar>"
    )
    bar = (_REPO / "web" / "src" / "components" / "TopBar.tsx").read_text()
    header = next(
        line for line in bar.splitlines() if 'className="glass-bar' in line
    )
    assert "bg-canvas/" not in header, f"sticky header is translucent: {header.strip()}"
    assert "backdrop-blur" not in header, (
        "backdrop-blur on an opaque bar is dead weight and implies translucency"
    )
    assert "glass-slab-top" in bar, "the control row lost its tinted slab"


# ---------------------------------------------------------------------------
# 6. the component layer, and the tinted (`-soft`) fills it fixed
#
# The earlier CTA fix repointed 51 call sites by hand and said in
# its own notes that doing so without extracting a component "guarantees call
# site 52 reintroduces it". These tests pin the component, and the half of the
# contrast bug the CTA fix never covered: the state pill.
# ---------------------------------------------------------------------------

_UI = _SRC / "components" / "ui"

# `bg-<fam>-soft` + `text-<fam>` fails AA in the LIGHT theme on all of these.
# (purple is 4.80:1 and already passed; it is included so the vocabulary is
# uniform rather than "the ones that happened to be broken".)
PILL_FAMILIES = ["blue", "green", "orange", "red", "purple"]


def _resolve(decls: dict[str, str], name: str) -> str | None:
    """Follow one level of `var(--other-token)` indirection.

    The dark blocks define `--color-blue-deep: var(--color-blue)` on purpose
    — a dark `-soft` fill is deep, so the family's own bright value is
    already the readable label. A hex-only parser reads those as missing and
    the whole suite goes quietly vacuous.
    """
    v = decls.get(name)
    if v and v.startswith("#"):
        return v
    return None


_VAR_DECL = re.compile(r"(--color-[a-z0-9-]+)\s*:\s*var\((--color-[a-z0-9-]+)\)\s*;")


@pytest.fixture(scope="module")
def themes_resolved(themes) -> dict[str, dict[str, str]]:
    """`themes`, with one level of var() indirection flattened to hex."""
    css = _TOKENS.read_text()
    aliases = {
        name: {m.group(1): m.group(2) for m in _VAR_DECL.finditer(_block(css, marker))}
        for name, marker in (
            ("light", ":root {"),
            ("dark (system)", "@media (prefers-color-scheme: dark)"),
            ("dark (data-theme)", ':root[data-theme="dark"]'),
        )
    }
    # The dark blocks are overrides layered on light, so their aliases layer too.
    out = {}
    for theme in ("light", "dark (system)", "dark (data-theme)"):
        t = dict(themes[theme])
        alias = {**aliases["light"], **aliases[theme]}
        for name, target in alias.items():
            if target in t:
                t[name] = t[target]
        out[theme] = t
    return out


@pytest.mark.parametrize("family", PILL_FAMILIES)
def test_pill_label_clears_aa_on_its_own_tint(themes_resolved, family):
    """The state pill is the `-soft` fill's only common use, and it renders at
    11px uppercase — i.e. it was failing contrast exactly where contrast
    matters most."""
    for theme in ("light", "dark (system)", "dark (data-theme)"):
        t = themes_resolved[theme]
        fill, label = t.get(f"--color-{family}-soft"), t.get(f"--color-{family}-deep")
        assert fill, f"--color-{family}-soft missing in {theme}"
        assert label, f"--color-{family}-deep missing (or unresolved) in {theme}"
        ratio = contrast(fill, label)
        assert ratio >= AA_NORMAL, (
            f"{theme}: text {label} on bg-{family}-soft {fill} is {ratio:.2f}:1, "
            f"below AA {AA_NORMAL}:1"
        )


def test_the_pill_bug_was_real(themes_resolved):
    """Guard the guard. If `bg-<fam>-soft text-<fam>` had always passed, the
    `-deep` tokens would be dead weight and the sweep below pointless."""
    light = themes_resolved["light"]
    failures = {
        fam: contrast(light[f"--color-{fam}-soft"], light[f"--color-{fam}"])
        for fam in PILL_FAMILIES
        if contrast(light[f"--color-{fam}-soft"], light[f"--color-{fam}"]) < AA_NORMAL
    }
    assert set(failures) == {"blue", "green", "orange", "red"}, failures


@pytest.mark.parametrize("family", PILL_FAMILIES)
def test_tailwind_exposes_the_deep_pill_label(family):
    tw = _TW.read_text()
    assert re.search(
        rf"""deep:\s*['"]var\(--color-{re.escape(family)}-deep\)['"]""", tw
    ), f"tailwind.config.js has no {family}.deep -> var(--color-{family}-deep)"


# A tinted fill may carry an alpha (`bg-red-soft/40`) and may be hover-scoped.
_SOFT_BG = re.compile(r"\b(?:hover:)?bg-(" + "|".join(PILL_FAMILIES) + r")-soft(?:/\d+)?\b")
_RUN_LITERAL = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")

# The selfmod draft-card renderer stays exempt from the record / white-label
# rules further down (one bg-red-600 + text-white pill left). Its tinted-pill
# cap below reached 0 and was removed.
_PILL_EXEMPT = "components/live/DraftCard.tsx"

def _soft_fill_offenders(path: Path) -> list[str]:
    out = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        for m in _RUN_LITERAL.finditer(line):
            run = m.group(0)[1:-1]
            bg = _SOFT_BG.search(run)
            if not bg:
                continue
            fam = bg.group(1)
            if re.search(rf"(?<![\w-])(?:hover:)?text-{fam}(?![\w-])", run):
                out.append(f"{path.name}:{lineno} bg-{fam}-soft + text-{fam}")
    return out


def test_no_bare_family_label_on_a_tinted_fill():
    # DraftCard.tsx's capped exemption reached 0 and was removed.
    offenders = []
    for path in sorted(_SRC.rglob("*.tsx")):
        offenders.extend(_soft_fill_offenders(path))
    assert not offenders, (
        "a tinted fill needs its AA-safe text-<family>-deep label:\n  "
        + "\n  ".join(offenders)
    )


def test_the_tinted_fill_rule_has_teeth(tmp_path):
    """Prove the matcher reacts to the pattern it is guarding against, in each
    form it actually takes in the tree, and leaves the fixed form alone."""
    f = tmp_path / "s.tsx"
    f.write_text(
        "const a = 'rounded-pill bg-green-soft px-2 text-2xs text-green'\n"
        "const b = 'border border-red/30 bg-red-soft/40 px-4 text-red'\n"
        "const c = 'hover:bg-red-soft hover:text-red'\n"
        "const d = 'bg-green-soft text-green-deep'\n"
        "const e = 'bg-blue text-on-blue'\n"
    )
    found = _soft_fill_offenders(f)
    assert len(found) == 3, found
    assert all(":4 " not in x and ":5 " not in x for x in found), found


# ---------------------------------------------------------------------------
# 7. the primitives themselves
# ---------------------------------------------------------------------------


def test_the_component_layer_exists():
    for name in ("accents.ts", "AccentButton.tsx", "GhostButton.tsx",
                 "StatePill.tsx", "IconButton.tsx", "index.ts"):
        assert (_UI / name).is_file(), f"missing primitive: components/ui/{name}"


def _literal_map(src: str, name: str) -> dict[str, str]:
    body = src.split(f"{name}: Record<", 1)[1].split("= {", 1)[1].split("\n}", 1)[0]
    return {
        m.group(1): m.group(2)
        for m in re.finditer(r"'([\w-]+)':\s*'([^']*)'", body)
    }


def test_every_accent_pairs_its_own_label():
    """The whole point of the component: the fill and the label travel
    together. A map entry that pairs `bg-blue` with `text-on-green` would
    compile, render, and be wrong."""
    src = (_UI / "accents.ts").read_text()
    fills = _literal_map(src, "ACCENT_FILL")
    assert set(fills) == set(FAMILIES), set(fills) ^ set(FAMILIES)
    for family, classes in fills.items():
        assert f"bg-{family} " in classes + " ", (family, classes)
        assert f"text-on-{family}" in classes, (family, classes)


def test_every_pill_tone_pairs_its_own_label():
    src = (_UI / "accents.ts").read_text()
    tints = _literal_map(src, "PILL_TINT")
    for tone, classes in tints.items():
        if tone == "neutral":
            continue
        assert "-soft" in classes or "-tint" in classes, (tone, classes)
        assert "-deep" in classes, (
            f"pill tone {tone!r} must use an AA-safe -deep label: {classes}"
        )


def test_the_accent_pairing_is_not_interpolated():
    """Tailwind's scanner reads source text. A class built as
    `bg-${family}` is invisible to it and the style silently never ships."""
    src = (_UI / "accents.ts").read_text()
    assert "${" not in src, "accent classes must be written out, never interpolated"


def test_call_sites_cannot_pass_a_label_colour():
    """AccentButton takes `accent`, not a colour. If a `className` could carry
    `text-white`, the component would be decoration rather than a guarantee —
    so no call site is allowed to put one there."""
    offenders = []
    for path in sorted(_SRC.rglob("*.tsx")):
        src = path.read_text()
        for m in re.finditer(r"<AccentButton\b[^>]*>", src, re.S):
            if re.search(r"\btext-(white|paper)\b", m.group(0)):
                lineno = src[: m.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(_REPO)}:{lineno}")
    assert not offenders, "AccentButton call sites passing a raw label: " + ", ".join(offenders)


# A style record splits the pair across two keys —
#     { label: 'Connected', bg: 'bg-green-soft', color: 'text-green' }
# — so the two classes sit in SEPARATE string literals and the per-literal
# rule above cannot see them, even though they land on one element at render
# time. Seven files were still failing AA this way after the literal sweep.
_RECORD = re.compile(r"\{[^{}]*\}", re.S)


def _record_offenders(path: Path) -> list[str]:
    src = path.read_text()
    out = []
    for m in _RECORD.finditer(src):
        body = m.group(0)
        for fam in PILL_FAMILIES:
            if re.search(rf"'bg-{fam}-soft'", body) and re.search(rf"'text-{fam}'", body):
                out.append(f"{path.name}:{src[:m.start()].count(chr(10)) + 1} {fam}")
    return out


def test_no_style_record_splits_a_failing_pair():
    offenders, exempt = [], []
    for path in sorted(_SRC.rglob("*.tsx")):
        found = _record_offenders(path)
        (exempt if _PILL_EXEMPT in path.as_posix() else offenders).extend(found)
    assert not offenders, (
        "a { bg, color } record must pair the tint with its -deep label:\n  "
        + "\n  ".join(offenders)
    )


def test_the_style_record_rule_has_teeth(tmp_path):
    f = tmp_path / "s.tsx"
    f.write_text(
        "const A = {\n"
        "  connected: { label: 'Connected', bg: 'bg-green-soft', color: 'text-green' },\n"
        "  fixed: { label: 'Fixed', bg: 'bg-green-soft', color: 'text-green-deep' },\n"
        "  dot: { bg: 'bg-blue-soft', color: 'text-blue-deep', dot: 'bg-blue' },\n"
        "}\n"
    )
    found = _record_offenders(f)
    assert len(found) == 1 and found[0].endswith(" green"), found


# ---------------------------------------------------------------------------
# 8. theme-blind Tailwind-palette fills
#
# The rule in section 3 only knows the token FAMILIES, and its `bg-<fam>`
# regex ends in `(?![\w/-])` so that `bg-blue/10` is not mistaken for a solid
# fill. A numeric Tailwind shade — `bg-red-500` — slips through that same
# guard, which is how two `bg-red-500 text-white` controls survived the whole
# call-site sweep: SwipeableRow's delete action and TaskListPage's "Delete
# forever". White on Tailwind red-500 (#EF4444) measures 3.76:1, under AA.
#
# The deeper problem is not the one shade. A numeric palette fill is the same
# hex in both themes, so its label contrast is whatever it happens to be —
# the `--color-on-<fam>` tokens exist precisely so that pair can follow the
# theme. Danger fills belong to the `red` family like every other accent.
# ---------------------------------------------------------------------------

_PALETTE_BG = re.compile(r"\bbg-(?:[a-z]+)-\d{2,3}\b")


def _rel(path: Path) -> str:
    """Repo-relative when it can be — the teeth test reads a tmp_path file."""
    try:
        return str(path.relative_to(_REPO))
    except ValueError:
        return path.name


def _palette_offenders(path: Path) -> list[str]:
    out = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        for run in _RUNS.split(line):
            m = _PALETTE_BG.search(run)
            if m and _LABEL.search(run):
                out.append(
                    f"{_rel(path)}:{lineno} "
                    f"{m.group(0)} + {_LABEL.search(run).group(0)}"
                )
    return out


def test_no_theme_blind_palette_fill_carries_a_white_label():
    offenders, exempt = [], []
    for path in sorted(_SRC.rglob("*.tsx")):
        found = _palette_offenders(path)
        (exempt if _PILL_EXEMPT in path.as_posix() else offenders).extend(found)
    assert not offenders, (
        "a solid fill must come from a token family so its label can follow "
        "the theme (bg-red -> text-on-red), not a fixed Tailwind shade:\n  "
        + "\n  ".join(offenders)
    )


def test_the_palette_fill_rule_has_teeth(tmp_path):
    """The regex above must catch the exact shape that got through."""
    f = tmp_path / "s.tsx"
    f.write_text(
        "<button className=\"rounded-pill bg-red-500 px-3 text-white\" />\n"
        "<button className=\"rounded-pill bg-red px-3 text-on-red\" />\n"
        "<div className=\"bg-red-500/10 text-red-deep\" />\n"
    )
    found = _palette_offenders(f)
    assert len(found) == 1 and "bg-red-500 + text-white" in found[0], found
