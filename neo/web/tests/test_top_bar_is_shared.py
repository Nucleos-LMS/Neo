"""Every screen renders THE top bar — components/TopBar.tsx — never its own.

Avery ("So we have notifications, sometimes pinned left sometimes
jumping to right. Then we have tabs, jumping position. Then we have page
specific items, also jumping location. Lock"): ten pages each hand-built the
same bar from the same parts. Lanes edited one page at a time, so Home kept
the bell on the left, Apps and Tasks moved it right, the tabs sat wherever
the title left room, and the page's own buttons drifted with them. Nothing
pinned a cross-screen contract, so nothing ever converged.

This is that contract. It reads the TSX source (same convention as
test_task_header_layout.py: web's own tests cover behaviour, these
cover shape) and fails the gate when:

  * a page file renders AccountMenu, NotificationBell or AppNav itself, or
    opens its own sticky <header>;
  * any of the screens that carry the bar stops rendering <TopBar>;
  * TopBar's slot order changes: account, bell, lead, title, tabs, actions;
  * the tabs regain a margin that lets them drift inside their track.

Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SRC = _REPO / "web" / "src"
_TOP_BAR = _SRC / "components" / "TopBar.tsx"
_APP_NAV = _SRC / "components" / "AppNav.tsx"

# The screens that carry the bar. Add a page here when it gets one; a page
# that quietly drops <TopBar> for its own markup fails below.
_PAGES_WITH_BAR = [
    "pages/HomePage.tsx",
    "pages/TaskListPage.tsx",
    "pages/AppsPage.tsx",
    "pages/AppPage.tsx",
    "pages/AppSettingsPage.tsx",
    "pages/SkillsPage.tsx",
    "pages/FilesPage.tsx",
    "pages/IntegrationsPage.tsx",
    "pages/settings/SettingsLayout.tsx",
]

_CHROME = ("<AccountMenu", "<NotificationBell", "<AppNav")


def _sources(sub: str) -> list[Path]:
    return sorted(
        p for p in (_SRC / sub).rglob("*.tsx")
        if ".test." not in p.name and p.name != "TopBar.tsx"
    )


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def test_only_top_bar_renders_the_chrome():
    """AccountMenu, NotificationBell and AppNav are rendered in exactly one
    place. A page that mounts one of them itself has started its own bar."""
    offenders = []
    for p in _sources(""):
        code = _read(p)
        for tag in _CHROME:
            if tag in code:
                offenders.append(f"{p.relative_to(_SRC)}: renders {tag}")
    assert not offenders, (
        "the chrome is rendered outside components/TopBar.tsx — every screen "
        "must go through <TopBar> so the bell, tabs and actions sit in the same "
        "place everywhere:\n  " + "\n  ".join(offenders)
    )


def test_no_page_opens_its_own_sticky_header():
    offenders = []
    for p in _sources("pages"):
        for n, line in enumerate(_read(p).splitlines(), 1):
            if "<header" in line and "sticky" in line:
                offenders.append(f"{p.relative_to(_SRC)}:{n}: {line.strip()[:80]}")
    assert not offenders, (
        "a page opened its own sticky <header> instead of <TopBar>:\n  " + "\n  ".join(offenders)
    )


def test_every_screen_with_a_bar_renders_top_bar():
    missing = []
    for rel in _PAGES_WITH_BAR:
        code = _read(_SRC / rel)
        if "<TopBar" not in code or "components/TopBar'" not in code:
            missing.append(rel)
    assert not missing, f"these screens no longer render <TopBar>: {missing}"


def test_top_bar_slot_order_is_fixed():
    """Left to right: account, bell, lead, title (+meta), tabs, actions."""
    code = _read(_TOP_BAR)
    row = code.split("data-top-bar-row", 1)[1]
    order = ["<AccountMenu", "<NotificationBell", "{lead}", "<h1", "{meta", "<AppNav", "{actions}"]
    positions = [row.find(tok) for tok in order]
    assert all(i >= 0 for i in positions), dict(zip(order, positions))
    assert positions == sorted(positions), (
        "TopBar's slots moved — the order is account, bell, lead, title, tabs, "
        f"actions; found {dict(zip(order, positions))}"
    )


def test_top_bar_centres_the_tabs_between_two_equal_tracks():
    """The tabs live in their own auto track between two minmax(0,1fr)
    tracks, so they sit at the bar's centre on every screen however wide the
    title or the page's buttons are. A flex row with ml-auto puts them
    wherever the title leaves room — which is the drift Avery circled."""
    code = _read(_TOP_BAR)
    assert "grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]" in code, (
        "the bar's row is no longer the three-track grid; the tabs will drift "
        "with the title and the actions again"
    )
    nav = _read(_APP_NAV)
    # The class may be a literal or a clsx(...) call (compact lane).
    m = re.search(r'<nav className=(\{[^\n]*\}|"[^"]*")', nav)
    assert m, "AppNav's <nav> is gone"
    assert "ml-auto" not in re.findall(r"[\w:\[\]()/.-]+", m.group(1)), (
        "AppNav carries ml-auto again — TopBar owns where the tabs sit"
    )


def test_top_bar_has_one_width_and_one_glass():
    """One max-w, the Tasks/Apps frost, the solid status-bar strip."""
    code = _read(_TOP_BAR)
    widths = set(re.findall(r"max-w-\[(\d+rem)\]", code))
    assert len(widths) == 1, f"TopBar has more than one width: {widths}"
    header = next(l for l in code.splitlines() if 'className="glass-bar' in l)
    assert "glass-frost" in header and "sticky top-0" in header, header.strip()
    assert "h-[env(safe-area-inset-top)] bg-canvas" in code, (
        "the solid status-bar strip above the glass is gone"
    )


def _actions_block(code: str) -> str | None:
    """The JSX passed to <TopBar actions={...}>, brace-balanced."""
    i = code.find("actions={")
    if i < 0:
        return None
    i += len("actions={")
    depth = 1
    for j in range(i, len(code)):
        if code[j] == "{":
            depth += 1
        elif code[j] == "}":
            depth -= 1
            if depth == 0:
                return code[i:j]
    return None


def test_the_primary_action_is_the_rightmost_button_on_every_page():
    """Avery: "put plus new button on both pages on the right
    side". Tasks had + New left of Call while Apps had + Add app at the far
    right, so the primary button jumped a slot between the two tabs. The
    primary pill is always the LAST action in the bar."""
    checked = 0
    for rel in _PAGES_WITH_BAR:
        block = _actions_block(_read(_SRC / rel))
        if not block or "TOP_BAR_PRIMARY_PILL" not in block:
            continue
        checked += 1
        pills = re.findall(r"TOP_BAR_(?:PRIMARY_PILL|SECONDARY_PILL|ICON_BUTTON)", block)
        assert pills[-1] == "TOP_BAR_PRIMARY_PILL", (
            f"{rel}: the primary (+) action is not the rightmost button in the "
            f"bar — order is {pills}"
        )
    assert checked >= 2, "expected Tasks and Apps to carry a primary pill"
