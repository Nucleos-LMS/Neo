"""Skills are rows, not files (Alex: "Skills should live in the
db, just like apps and connections and settings").

These pin the three things the move exists to fix, plus the two refusals
that keep it from quietly making the prompt worse:

  * a row survives where a file did not — ``skills/`` is gitignored, so 30 of
    32 skill files lived only on one box's disk;
  * the policy/procedure classification rides ON the skill, instead of a
    hardcoded dict in the loader (which is where it had to live while the
    files could not ship);
  * a user-scoped skill is keyed by EMAIL, so every user has one — not just
    whoever the loader's slug map happened to name.
"""
from __future__ import annotations

import importlib
import sqlite3
import sys
from pathlib import Path

import pytest



@pytest.fixture()
def skills(monkeypatch, tmp_path):
    db = tmp_path / "skills.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT,"
                 " is_primary INTEGER)")
    conn.executemany("INSERT INTO users VALUES (?,?,?)", [
        ("alex@example.com", "super_admin", 1),
        ("blair@example.com", "member", 0),
        ("mailbox1130@mail.example", "guest", 0),
    ])
    conn.commit()
    conn.close()
    from neo.core import org_skills
    importlib.reload(org_skills)
    return org_skills


def _policy(**over):
    base = {"name": "email-tone", "scope": "user",
            "owner_email": "blair@example.com", "body": "Write short."}
    base.update(over)
    return base


# --- the row itself --------------------------------------------------------

def test_a_saved_skill_reads_back(skills):
    skills.save_skill(_policy(), actor="blair@example.com")
    got = skills.get_skill("email-tone", owner_email="blair@example.com")
    assert got["body"] == "Write short."
    assert got["kind"] == "policy"        # the safe default: always inline
    assert got["owner_email"] == "blair@example.com"


def test_saving_the_same_name_updates_rather_than_piles_up(skills):
    skills.save_skill(_policy(), actor="blair@example.com")
    skills.save_skill(_policy(body="Write shorter."), actor="blair@example.com")
    mine = [s for s in skills.list_skills(owner_email="blair@example.com")
            if s["name"] == "email-tone"]
    assert len(mine) == 1
    assert mine[0]["body"] == "Write shorter."


def test_a_procedure_without_a_trigger_is_refused(skills):
    """The body stops being composed and the index line replacing it says
    nothing — strictly worse than not classifying it at all."""
    with pytest.raises(ValueError, match="trigger"):
        skills.save_skill(_policy(kind="procedure"), actor="blair@example.com")
    skills.save_skill(_policy(kind="procedure", trigger="when scheduling"),
                      actor="blair@example.com")


# --- who may write what ----------------------------------------------------

def test_you_cannot_write_someone_elses_skill(skills):
    with pytest.raises(ValueError, match="your own"):
        skills.save_skill(_policy(owner_email="alex@example.com"),
                          actor="blair@example.com")


def test_a_global_skill_is_super_admin_only(skills):
    """It composes into everyone's prompt, so it is a change to Neo's
    shared behaviour — the same gate as editing Neo's code."""
    with pytest.raises(ValueError, match="super admin"):
        skills.save_skill(_policy(scope="global", owner_email=None),
                          actor="blair@example.com")
    saved = skills.save_skill(_policy(scope="global", owner_email=None),
                              actor="alex@example.com")
    assert saved["scope"] == "global"


def test_a_guest_cannot_author_skills(skills):
    with pytest.raises(ValueError, match="org members"):
        skills.save_skill(_policy(owner_email="mailbox1130@mail.example"),
                          actor="mailbox1130@mail.example")


def test_listing_never_leaks_another_users_skills(skills):
    skills.save_skill(_policy(owner_email="alex@example.com",
                              name="alex-only", body="private"),
                      actor="alex@example.com")
    names = {s["name"] for s in skills.list_skills(
        owner_email="blair@example.com")}
    assert "alex-only" not in names


# --- the import ------------------------------------------------------------

@pytest.fixture()
def tree(tmp_path):
    base = tmp_path / "skills"
    (base / "global").mkdir(parents=True)
    (base / "users" / "blair").mkdir(parents=True)
    (base / "global" / "calendaring.md").write_text(
        "---\nname: calendaring\ntitle: Calendaring\n---\nCheck both calendars.\n")
    (base / "users" / "blair" / "response-style.md").write_text(
        "---\nname: response-style\ntitle: Style\nscope: user\n---\nBe brief.\n")
    return base


def test_import_lifts_the_tree_into_rows(skills, tree):
    report = skills.import_from_files(actor="alex@example.com", skills_dir=tree)
    assert not report["failed"], report["failed"]
    assert len(report["imported"]) == 2
    assert skills.get_skill("calendaring", scope="global")["body"].strip() \
        == "Check both calendars."
    # Keyed by the real address, resolved from the directory slug.
    mine = skills.get_skill("response-style", owner_email="blair@example.com")
    assert mine is not None and mine["owner_email"] == "blair@example.com"


def test_import_is_idempotent_and_never_clobbers_an_edit(skills, tree):
    skills.import_from_files(actor="alex@example.com", skills_dir=tree)
    skills.save_skill({"name": "response-style", "scope": "user",
                       "owner_email": "blair@example.com",
                       "body": "Edited in the app."},
                      actor="blair@example.com")
    again = skills.import_from_files(actor="alex@example.com", skills_dir=tree)
    assert again["imported"] == []
    assert "response-style" in again["skipped"]
    assert skills.get_skill("response-style",
                            owner_email="blair@example.com")["body"] \
        == "Edited in the app."


def test_import_seeds_the_classification_from_the_loader_triage(skills, tree):
    """calendaring is a PROCEDURE in the loader's triage table; the import is
    where that knowledge moves onto the row so the table can retire."""
    skills.import_from_files(actor="alex@example.com", skills_dir=tree)
    row = skills.get_skill("calendaring", scope="global")
    assert row["kind"] == "procedure"
    assert row["trigger"], "a procedure row must carry its own trigger"


def test_an_unresolvable_user_directory_is_reported_not_guessed(skills, tmp_path):
    base = tmp_path / "skills"
    (base / "users" / "nobodyhere").mkdir(parents=True)
    (base / "users" / "nobodyhere" / "x.md").write_text("---\nname: x\n---\nhi\n")
    report = skills.import_from_files(actor="alex@example.com", skills_dir=base)
    assert report["imported"] == []
    assert any("nobodyhere" in f["error"] for f in report["failed"])
