"""Tests for the skills layer loader (neo/core/skills_loader.py)."""

import importlib
import sys
from pathlib import Path

import pytest



@pytest.fixture
def loader(monkeypatch, tmp_path):
    """Import skills_loader with SKILLS_DIR pointed at a throwaway skills dir
    holding a small "calendaring" skill, global plus one per-user override.

    The public tree ships no calendaring skill (that text lives in each
    deployment's own skill store), so these tests build the files they read
    instead of assuming a checkout carries them.
    """
    from neo.core import skills_loader as mod

    gdir = tmp_path / "skills" / "global"
    udir = tmp_path / "skills" / "users" / "alex"
    gdir.mkdir(parents=True)
    udir.mkdir(parents=True)
    (gdir / "calendaring.md").write_text(
        "---\nname: calendaring\ntitle: Calendaring & Scheduling\n---\n"
        "Work calendar is Outlook. PERSONAL calendar is free/busy-only: "
        "never reveal event details.\n",
        encoding="utf-8",
    )
    (udir / "calendaring.md").write_text(
        "---\nname: calendaring\ntitle: Calendaring & Scheduling\n---\n"
        "Alex's WORK calendar is Outlook since 2026-06-04.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NEO_SKILLS_DIR", str(tmp_path / "skills"))
    importlib.reload(mod)
    yield mod
    monkeypatch.delenv("NEO_SKILLS_DIR", raising=False)
    importlib.reload(mod)


def test_global_calendaring_loads_for_unknown_user(loader):
    out = loader.load_skills(user="someone_new")
    # Title comes from the frontmatter, so this also proves frontmatter
    # actually parsed (it silently did not when PyYAML was missing).
    assert "Calendaring" in out
    assert "Outlook" in out
    assert "PERSONAL" in out
    # the global file does not pin one person's name
    assert "Alex's WORK calendar" not in out


def test_per_user_override_beats_global(loader):
    skills = {s.name: s for s in loader.iter_skills(user="alex")}
    cal = skills["calendaring"]
    assert cal.scope == "user"
    assert cal.user == "alex"
    out = loader.load_skills(user="alex")
    assert "Alex's WORK calendar" in out
    assert "2026-06-04" in out


def test_calendaring_reachable_on_voice_and_slack(loader):
    """A procedure skill reaches BOTH surfaces, by different routes: voice (no
    file tool) keeps the body inline; slack gets an index line whose trigger
    routes to it, plus the guardrail that binds before the file is read."""
    voice = loader.load_skills(user="alex", surface="voice")
    assert "Calendaring" in voice, "voice must keep the body inline"

    slack = loader.load_skills(user="alex", surface="slack")
    trigger, guardrail = loader.PROCEDURE_INDEX["calendaring"]
    assert trigger in slack, "slack must still be routed to calendaring"
    assert "calendaring.md" in slack, "slack must be told where to read it"
    assert guardrail in slack, "the both-calendars rule must survive indexing"


def test_empty_when_no_skills_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tmp_path / "nonexistent"))
    from neo.core import skills_loader as mod

    importlib.reload(mod)
    try:
        assert mod.load_skills(user="alex") == ""
        assert mod.iter_skills(user="alex") == []
    finally:
        monkeypatch.delenv("ECHO_SKILLS_DIR", raising=False)
        importlib.reload(mod)


def test_disabled_skill_dropped(monkeypatch, tmp_path):
    gdir = tmp_path / "global"
    gdir.mkdir(parents=True)
    (gdir / "email.md").write_text(
        "---\nname: email\nenabled: false\n---\nnever auto-send\n",
        encoding="utf-8",
    )
    (gdir / "crm.md").write_text(
        "---\nname: crm\n---\nuse hubspot\n", encoding="utf-8"
    )
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tmp_path))
    from neo.core import skills_loader as mod

    importlib.reload(mod)
    try:
        names = {s.name for s in mod.iter_skills()}
        assert "crm" in names
        assert "email" not in names
    finally:
        monkeypatch.delenv("ECHO_SKILLS_DIR", raising=False)
        importlib.reload(mod)


def test_applies_to_surface_filter(monkeypatch, tmp_path):
    gdir = tmp_path / "global"
    gdir.mkdir(parents=True)
    (gdir / "voiceonly.md").write_text(
        '---\nname: voiceonly\napplies_to: ["voice"]\n---\nspeak slowly\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tmp_path))
    from neo.core import skills_loader as mod

    importlib.reload(mod)
    try:
        assert "voiceonly" in {s.name for s in mod.iter_skills(surface="voice")}
        assert "voiceonly" not in {s.name for s in mod.iter_skills(surface="slack")}
    finally:
        monkeypatch.delenv("ECHO_SKILLS_DIR", raising=False)
        importlib.reload(mod)


# --- skill triage: procedures indexed, policy inline ---------
#
# Shipping all 28 skill bodies on every API call was ~37k tokens of a ~66k
# cold-start prefix write, and carrying context is ~87% of the bill. These
# tests pin the SAFETY properties of the split, not the byte count.


def _write_skill(d: Path, name: str, title: str, body: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(
        f"---\nname: {name}\ntitle: {title}\n---\n{body}\n", encoding="utf-8"
    )


@pytest.fixture
def tmp_loader(monkeypatch, tmp_path):
    """skills_loader pointed at a throwaway skills dir we control."""
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tmp_path))
    from neo.core import skills_loader as mod

    importlib.reload(mod)
    yield mod
    monkeypatch.delenv("ECHO_SKILLS_DIR", raising=False)
    importlib.reload(mod)


def test_policy_bodies_stay_inline_on_an_indexed_surface(tmp_loader):
    """A rule the model must obey can never be behind a `cat` it has to
    decide to run — it cannot know to fetch a constraint it has not read."""
    g = Path(tmp_loader.SKILLS_DIR) / "global"
    _write_skill(g, "no-spending", "No Spending", "NEVER_SPEND_MARKER")
    _write_skill(g, "email", "Email", "EMAIL_RECIPE_MARKER")

    out = tmp_loader.load_skills(user=None, surface="web")
    assert "NEVER_SPEND_MARKER" in out, "policy body must ship inline"
    assert "EMAIL_RECIPE_MARKER" not in out, "procedure body must not ship"


def test_indexed_procedure_emits_trigger_path_and_guardrail(tmp_loader):
    g = Path(tmp_loader.SKILLS_DIR) / "global"
    _write_skill(g, "email", "Email", "EMAIL_RECIPE_MARKER")

    out = tmp_loader.load_skills(user=None, surface="web")
    trigger, guardrail = tmp_loader.PROCEDURE_INDEX["email"]
    assert trigger in out, "index line must carry the trigger (the WHEN)"
    assert str(g / "email.md") in out, "index must give a readable path"
    assert guardrail in out, "a procedure's hard rule must survive indexing"
    assert "cat " in out


def test_every_indexed_skill_has_a_nonempty_trigger(tmp_loader):
    """An index line with a vague trigger is how the model ends up
    improvising the recipe instead of reading it."""
    for name, (trigger, _guard) in tmp_loader.PROCEDURE_INDEX.items():
        assert trigger.strip(), f"{name} has no trigger"
        assert len(trigger) > 20, f"{name} trigger is too thin to route on: {trigger!r}"


def test_policy_and_procedure_sets_are_disjoint(tmp_loader):
    overlap = tmp_loader.POLICY_SKILLS & set(tmp_loader.PROCEDURE_INDEX)
    assert not overlap, f"a skill cannot be both policy and procedure: {overlap}"


def test_unclassified_skill_stays_inline(tmp_loader):
    """Fail safe: a skill nobody has triaged behaves exactly as before."""
    g = Path(tmp_loader.SKILLS_DIR) / "global"
    _write_skill(g, "brand-new-thing", "Brand New", "UNTRIAGED_MARKER")

    out = tmp_loader.load_skills(user=None, surface="web")
    assert "UNTRIAGED_MARKER" in out


def test_surface_without_file_access_keeps_every_body_inline(tmp_loader):
    """voice is the fast layer — no tools, so a `cat` instruction would
    hide the recipe behind a command it cannot run."""
    g = Path(tmp_loader.SKILLS_DIR) / "global"
    _write_skill(g, "email", "Email", "EMAIL_RECIPE_MARKER")

    for surface in ("voice", None):
        out = tmp_loader.load_skills(user=None, surface=surface)
        assert "EMAIL_RECIPE_MARKER" in out, f"{surface} must keep bodies inline"


def test_indexing_actually_shrinks_the_prompt(tmp_loader):
    g = Path(tmp_loader.SKILLS_DIR) / "global"
    _write_skill(g, "email", "Email", "X" * 8000)

    indexed = tmp_loader.load_skills(user=None, surface="web")
    inline = tmp_loader.load_skills(user=None, surface="voice")
    assert len(indexed) < len(inline) / 4


# ---------------------------------------------------------------------------
# Skills in the database. The loader composes four layers,
# each shadowing the previous BY NAME:
#     file:global  <  db:global  <  file:user  <  db:user
# so a row always beats a file, and the files keep working untouched on any
# box where the import has not run.
# ---------------------------------------------------------------------------

import sqlite3


@pytest.fixture
def db_loader(monkeypatch, tmp_path):
    """skills_loader over a throwaway skills tree AND a throwaway state.db."""
    db = tmp_path / "state.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT,"
                 " is_primary INTEGER)")
    conn.executemany("INSERT INTO users VALUES (?,?,?)", [
        ("alex@example.com", "super_admin", 1),
        ("blair@example.com", "member", 0),
    ])
    conn.commit()
    conn.close()
    monkeypatch.setenv("NEO_STATE_DB", str(db))

    tree = tmp_path / "skills"
    (tree / "global").mkdir(parents=True)
    (tree / "global" / "tone.md").write_text(
        "---\nname: tone\ntitle: Tone\n---\nFROM THE FILE.\n")
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tree))

    from neo.core import org_skills
    importlib.reload(org_skills)
    from neo.core import skills_loader as mod
    importlib.reload(mod)
    return mod, org_skills


def test_a_row_shadows_a_file_of_the_same_name(db_loader):
    loader, skills = db_loader
    assert "FROM THE FILE." in loader.load_skills(user="alex@example.com")
    skills.save_skill({"name": "tone", "scope": "global",
                       "body": "FROM THE ROW."}, actor="alex@example.com")
    out = loader.load_skills(user="alex@example.com")
    assert "FROM THE ROW." in out
    assert "FROM THE FILE." not in out


def test_a_users_own_row_shadows_the_global_one(db_loader):
    loader, skills = db_loader
    skills.save_skill({"name": "tone", "scope": "global", "body": "ORG RULE."},
                      actor="alex@example.com")
    skills.save_skill({"name": "tone", "scope": "user", "body": "BLAIR RULE.",
                       "owner_email": "blair@example.com"},
                      actor="blair@example.com")
    blair = loader.load_skills(user="blair@example.com")
    assert "BLAIR RULE." in blair and "ORG RULE." not in blair
    # ...and nobody else sees it.
    assert "BLAIR RULE." not in loader.load_skills(user="alex@example.com")


def test_a_procedure_row_loads_as_an_index_line_carrying_its_guardrail(db_loader):
    loader, skills = db_loader
    skills.save_skill({
        "name": "esignature", "scope": "global", "body": "SECRET RECIPE BODY.",
        "kind": "procedure", "trigger": "sending a contract for e-signature",
        "guardrail": "Place a field on EVERY blank.",
    }, actor="alex@example.com")
    out = loader.load_skills(user="alex@example.com", surface="web")
    assert "SECRET RECIPE BODY." not in out       # body is not carried
    assert "sending a contract for e-signature" in out
    assert "neo skill read esignature" in out      # ...and is reachable (`neo` → tools/skill.py)
    assert "Place a field on EVERY blank." in out  # binds before the read


def test_a_procedure_row_still_inlines_where_there_is_no_file_tool(db_loader):
    """Voice is the fast layer: an index line there hides the recipe behind a
    command the surface cannot run."""
    loader, skills = db_loader
    skills.save_skill({
        "name": "esignature", "scope": "global", "body": "SECRET RECIPE BODY.",
        "kind": "procedure", "trigger": "sending a contract",
    }, actor="alex@example.com")
    assert "SECRET RECIPE BODY." in loader.load_skills(
        user="alex@example.com", surface="voice")


def test_an_unreadable_database_degrades_to_the_files(db_loader, monkeypatch):
    """Prompt assembly must never go down because the table is missing,
    locked, or on an older schema."""
    loader, _ = db_loader
    monkeypatch.setenv("NEO_STATE_DB", "/nonexistent/dir/state.db")
    out = loader.load_skills(user="alex@example.com")
    assert "FROM THE FILE." in out


def test_every_user_gets_their_own_skills_not_just_the_hardcoded_one(db_loader):
    """skill_user_for used to map ONLY alex, so skills/users/blair/ and
    skills/users/robin/ existed on disk and loaded for nobody."""
    loader, _ = db_loader
    assert loader.skill_user_for("blair@example.com") == "blair@example.com"
    assert loader.skill_user_for("robin@example.com") == "robin@example.com"
    assert loader.skill_user_for(None) is None


def test_a_slug_collision_does_not_leak_one_persons_rules_to_another(db_loader, tmp_path):
    """The legacy directory name is only an email's LOCAL PART, so two
    addresses in different domains claim the same folder."""
    loader, _ = db_loader
    tree = Path(loader.SKILLS_DIR)
    (tree / "users" / "blair").mkdir(parents=True)
    (tree / "users" / "blair" / "private.md").write_text(
        "---\nname: private\n---\nBLAIR PRIVATE FILE.\n")
    importlib.reload(loader)
    assert "BLAIR PRIVATE FILE." in loader.load_skills(user="blair@example.com")
    # Same local part, different person: must not pick up her directory.
    assert "BLAIR PRIVATE FILE." not in loader.load_skills(user="mailbox1142@mail.example")


def test_browser_recording_guardrail_disambiguates_signin_intent(loader):
    """'Sign in to X' / 'connect X' matched the browser-recording
    trigger and produced a watch-only browser card instead of CONNECT_CARD.
    The index-level guardrail (shown even before the file is read) must
    redirect that intent to connect.md, since the body file itself
    (skills/global/browser-recording.md) is gitignored and not guaranteed
    to be present in a worktree or on every box."""
    trigger, guardrail = loader.PROCEDURE_INDEX["browser-recording"]
    assert "ALREADY-authenticated" in trigger
    assert "CONNECT_CARD" in guardrail
    assert "connect.md" in guardrail
    assert "sign in to X" in guardrail or "sign in" in guardrail.lower()
