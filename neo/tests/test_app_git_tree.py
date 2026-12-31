"""A real git repo per app, stored in the Neo DB.

The hole this closes: ``app_ui_versions`` is one row per file per write, so a
seven-file upload is seven unrelated versions. Nothing records that they
changed TOGETHER and BECAUSE OF one ask — you can roll back a file, not a
change. These tests pin the three properties that make the replacement worth
having: a changeset is atomic, the DB is authoritative (disk is a throwaway
cache), and build artifacts never get in.
"""
from __future__ import annotations

import importlib
import sqlite3 as _sq
import sys
import time as _t
import uuid as _u
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")


OWNER = "alex@example.com"
OTHER = "harper@example.com"


@pytest.fixture()
def git(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "git.db"))
    monkeypatch.setenv("NEO_APPS_ROOT", str(tmp_path / "apps"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_git
    importlib.reload(app_git)
    for email, role in ((OWNER, "super_admin"), (OTHER, "member")):
        _seed_user(org_apps, email, role, primary=(email == OWNER))
    org_apps.add_app(
        {"slug": "sample_portal", "display_name": "Sentinel Portal", "kind": "app",
         "identity_mode": "org", "category": "Other"},
        created_by=OWNER,
    )
    return app_git


def _seed_user(apps, email, role="member", primary=False):
    conn = _sq.connect(apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (_u.uuid4().hex, email, role, int(primary), int(_t.time())),
    )
    conn.commit()
    conn.close()


# --- the changeset is the unit ----------------------------------------------


def test_many_files_one_ask_is_one_commit(git):
    """The actual defect: seven put_file calls were seven versions. Seven
    files for one ask must be ONE entry in the history."""
    out = git.commit_changeset(
        "sample_portal",
        {f"src/f{i}.ts": f"export const n = {i}\n".encode() for i in range(7)},
        message="Port the dashboard to SQLite", actor=OWNER,
    )
    assert out["committed"] is True
    assert len(out["files"]) == 7
    entries = git.log("sample_portal")
    assert len(entries) == 1, "seven files became more than one changeset"
    assert entries[0]["message"] == "Port the dashboard to SQLite"
    assert entries[0]["actor"] == OWNER


def test_the_changeset_records_who_asked_and_why(git):
    git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                         message="First", actor=OWNER)
    git.commit_changeset("sample_portal", {"a.ts": b"2\n"},
                         message="Second", actor=OWNER)
    entries = git.log("sample_portal")
    assert [e["message"] for e in entries] == ["Second", "First"]
    assert all(e["actor"] == OWNER for e in entries)


def test_a_changeset_can_be_rolled_back_as_a_whole(git):
    """What app_ui_versions could not do: name ONE change and undo all of it."""
    git.commit_changeset(
        "sample_portal",
        {"a.ts": b"keep\n", "b.ts": b"keep\n"},
        message="Baseline", actor=OWNER,
    )
    first = git.head_sha("sample_portal")
    git.commit_changeset(
        "sample_portal",
        {"a.ts": b"broken\n", "b.ts": b"broken\n", "c.ts": b"broken\n"},
        message="The regression", actor=OWNER,
    )
    assert git.show_file("sample_portal", "a.ts") == b"broken\n"
    git.commit_changeset(
        "sample_portal",
        {"a.ts": b"keep\n", "b.ts": b"keep\n"},
        deletes=("c.ts",), message="Revert the regression", actor=OWNER,
    )
    assert git.show_file("sample_portal", "a.ts") == b"keep\n"
    assert git.show_file("sample_portal", "b.ts") == b"keep\n"
    with pytest.raises(FileNotFoundError):
        git.show_file("sample_portal", "c.ts")
    # And the rolled-back state is reachable by name, not just by luck.
    assert git.show_file("sample_portal", "a.ts", rev=first) == b"keep\n"


def test_a_commit_needs_a_message(git):
    with pytest.raises(ValueError, match="message"):
        git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                             message="  ", actor=OWNER)


def test_no_change_is_not_a_commit(git):
    git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                         message="First", actor=OWNER)
    out = git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                               message="Again", actor=OWNER)
    assert out["committed"] is False
    assert len(git.log("sample_portal")) == 1


def test_only_someone_who_may_manage_the_app_may_commit(git):
    """An app's source is what it DOES — same gate as changing the app."""
    with pytest.raises(PermissionError):
        git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                             message="not mine", actor=OTHER)


def test_commit_refuses_an_unknown_app(git):
    with pytest.raises((ValueError, PermissionError)):
        git.commit_changeset("never_registered", {"a.ts": b"1\n"},
                             message="x", actor=OWNER)


# --- the DB is authoritative, disk is a cache -------------------------------


def test_deleting_the_working_copy_loses_nothing(git, tmp_path):
    """The promise that makes this safe for a non-technical owner: the
    directory is a cache, and a Neo DB backup carries the history."""
    import shutil
    git.commit_changeset(
        "sample_portal",
        {"src/app.ts": b"export const x = 1\n", "README.md": b"# Sentinel\n"},
        message="Initial import", actor=OWNER,
    )
    git.commit_changeset("sample_portal", {"src/app.ts": b"export const x = 2\n"},
                         message="Bump x", actor=OWNER)
    head = git.head_sha("sample_portal")

    shutil.rmtree(git.repo_path("sample_portal"))
    assert not git.repo_path("sample_portal").exists()

    assert git.head_sha("sample_portal") == head, "HEAD lives in the DB"
    assert git.show_file("sample_portal", "src/app.ts") == b"export const x = 2\n"
    assert [e["message"] for e in git.log("sample_portal")] == \
        ["Bump x", "Initial import"]


def test_history_survives_a_rebuild_all_the_way_back(git):
    import shutil
    for i in range(4):
        git.commit_changeset("sample_portal", {"a.ts": f"{i}\n".encode()},
                             message=f"rev {i}", actor=OWNER)
    first = git.log("sample_portal")[-1]["sha"]
    shutil.rmtree(git.repo_path("sample_portal"))
    assert git.show_file("sample_portal", "a.ts", rev=first) == b"0\n"


def test_objects_dedupe_by_construction(git):
    """Content-addressed rows: the same blob across revisions is ONE row. This
    is why history in the DB is affordable at all."""
    git.commit_changeset("sample_portal", {"a.ts": b"same\n"},
                         message="one", actor=OWNER)
    before = git.stats("sample_portal")["objects"]
    # A second file with IDENTICAL content adds a tree + commit, never a
    # second copy of the blob.
    git.commit_changeset("sample_portal", {"b.ts": b"same\n"},
                         message="two", actor=OWNER)
    after = git.stats("sample_portal")["objects"]
    assert after - before <= 2, (
        f"identical content stored twice: {before} -> {after} objects"
    )


def test_removing_an_app_takes_its_tree_with_it(git):
    git.commit_changeset("sample_portal", {"a.ts": b"1\n"},
                         message="one", actor=OWNER)
    assert git.stats("sample_portal")["objects"] > 0
    git.remove("sample_portal")
    assert git.stats("sample_portal") == {
        "slug": "sample_portal", "objects": 0, "bytes": 0, "head": None}
    assert not git.repo_path("sample_portal").exists()


# --- export -----------------------------------------------------------------


def test_export_is_a_real_repository(git, tmp_path):
    """Alex's export case. One file, and what comes out is cloneable — no
    exporter to write and no format to invent."""
    import subprocess
    git.commit_changeset("sample_portal",
                         {"src/app.ts": b"export const x = 1\n"},
                         message="Initial import", actor=OWNER)
    dest = tmp_path / "sample_portal.bundle"
    git.bundle("sample_portal", dest)
    assert dest.is_file() and dest.stat().st_size > 0

    clone = tmp_path / "clone"
    out = subprocess.run(["git", "clone", "-q", str(dest), str(clone)],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert (clone / "src" / "app.ts").read_bytes() == b"export const x = 1\n"


def test_export_refuses_an_app_with_no_tree(git, tmp_path):
    with pytest.raises(ValueError, match="no source tree"):
        git.bundle("sample_portal", tmp_path / "x.bundle")


# --- source only, never build artifacts -------------------------------------
#
# Sentinel is the measurement: app-dist is a 2.2 MB better_sqlite3.node plus a
# 2.6 MB esbuild bundle that differs byte-for-byte on every rebuild. Fifty
# revisions is ~250 MB of undedupable binary in the Neo DB for ONE app.


@pytest.mark.parametrize("path", [
    "app-dist/better_sqlite3.node",
    "server/native/binding.node",
    "lib/thing.so",
    "vendor/tool.exe",
    "release.zip",
    "archive.tar.gz",
])
def test_compiled_output_is_refused(git, path):
    with pytest.raises(ValueError) as e:
        git.commit_changeset("sample_portal", {path: b"\x00binary"},
                             message="ship it", actor=OWNER)
    assert "source" in str(e.value).lower() or "build" in str(e.value).lower()


@pytest.mark.parametrize("path", [
    "node_modules/undici/index.js",
    "client/dist/index.js",
    "build/main.js",
    "app-dist/server.mjs",
])
def test_dependency_and_build_trees_are_refused(git, path):
    with pytest.raises(ValueError, match="build output|dependency"):
        git.commit_changeset("sample_portal", {path: b"x = 1\n"},
                             message="ship it", actor=OWNER)


def test_the_refusal_says_what_to_do_instead(git):
    """A rule with no reason gets worked around rather than followed."""
    with pytest.raises(ValueError) as e:
        git.commit_changeset("sample_portal",
                             {"app-dist/better_sqlite3.node": b"\x00"},
                             message="ship", actor=OWNER)
    assert "recipe" in str(e.value) or "release" in str(e.value)


def test_a_file_merely_named_like_a_build_dir_is_fine(git):
    """Segment matching, not substring: `dist.ts` is source."""
    out = git.commit_changeset("sample_portal",
                               {"src/dist.ts": b"export const d = 1\n",
                                "src/build.ts": b"export const b = 1\n"},
                               message="not artifacts", actor=OWNER)
    assert out["committed"] is True


def test_an_oversized_source_file_is_refused(git):
    big = b"x" * (git.MAX_FILE_BYTES + 1)
    with pytest.raises(ValueError, match="per-file limit"):
        git.commit_changeset("sample_portal", {"src/huge.ts": big},
                             message="big", actor=OWNER)


def test_the_tree_as_a_whole_is_capped(git, monkeypatch):
    """A cap that only counted the delta would let many small commits walk
    past it."""
    monkeypatch.setattr(git, "MAX_TREE_BYTES", 4096)
    with pytest.raises(ValueError, match="release store|over"):
        git.commit_changeset(
            "sample_portal",
            {f"src/f{i}.ts": b"y" * 600 for i in range(10)},
            message="too much", actor=OWNER,
        )


# --- path discipline --------------------------------------------------------


@pytest.mark.parametrize("path", ["../escape.ts", "src/../../x.ts"])
def test_a_path_cannot_escape_the_tree(git, path):
    with pytest.raises(ValueError, match="traverse"):
        git.commit_changeset("sample_portal", {path: b"x\n"},
                             message="nope", actor=OWNER)


def test_an_absolute_path_is_refused_not_relocated(git):
    """Silently turning "/etc/passwd" into "etc/passwd" lands the bytes
    somewhere the caller never named."""
    with pytest.raises(ValueError, match="absolute"):
        git.commit_changeset("sample_portal", {"/etc/passwd": b"x\n"},
                             message="nope", actor=OWNER)


def test_a_virtualenv_is_refused(git):
    """Caught by the dotfile rule rather than the build-dir rule — either way
    a dependency tree never reaches the history."""
    with pytest.raises(ValueError):
        git.commit_changeset("sample_portal", {"client/.venv/lib/x.py": b"x\n"},
                             message="nope", actor=OWNER)


def test_the_git_directory_itself_is_not_committable(git):
    with pytest.raises(ValueError):
        git.commit_changeset("sample_portal", {".git/config": b"x\n"},
                             message="nope", actor=OWNER)


def test_gitignore_is_the_one_allowed_dotfile(git):
    out = git.commit_changeset("sample_portal",
                               {".gitignore": b"app-dist/\n"},
                               message="ignore build output", actor=OWNER)
    assert out["committed"] is True


def test_an_empty_file_is_refused(git):
    with pytest.raises(ValueError, match="empty"):
        git.commit_changeset("sample_portal", {"src/a.ts": b""},
                             message="x", actor=OWNER)


def test_removing_the_app_record_removes_its_source_tree(git):
    """Lifecycle: a slug is re-registrable by anyone, so a fresh app must not
    inherit the last one's code — the same rule app_ui.remove_ui follows."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/a.ts": b"secret\n"},
                         message="one", actor=OWNER)
    assert git.stats("sample_portal")["objects"] > 0

    assert org_apps.remove_app("sample_portal", actor=OWNER)

    assert git.head_sha("sample_portal") is None
    assert git.stats("sample_portal")["objects"] == 0


# --- config is source too ----------------------------------------------------


def test_record_change_lands_in_the_same_history(git):
    """Change the egress list and the app behaves differently with no code
    touched. One `git log` has to show both kinds of change."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.update_app("sample_portal",
                        {"egress_domains": ["clickup.com"]}, actor=OWNER)

    subjects = [c["message"] for c in git.log("sample_portal")]
    assert subjects[0] == "Config: egress_domains"
    body = git.show_file("sample_portal", git.CONFIG_PATH)
    assert b"clickup.com" in body


def test_a_no_op_update_makes_no_commit(git):
    """The render is deterministic, so re-writing the same config must not
    pile up empty commits every time something calls update_app."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.update_app("sample_portal", {"category": "Finance"}, actor=OWNER)
    before = git.log("sample_portal")
    org_apps.update_app("sample_portal", {"category": "Finance"}, actor=OWNER)
    assert git.log("sample_portal") == before


def test_source_commit_carries_the_config_of_its_moment(git):
    """`git show <sha>:echo.app.json` has to say how the app was configured
    when THAT code shipped — a stale manifest would make it lie."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/a.ts": b"a\n"},
                         message="First", actor=OWNER)
    org_apps.update_app("sample_portal", {"category": "Finance"}, actor=OWNER)
    second = git.commit_changeset("sample_portal", {"src/b.ts": b"b\n"},
                                  message="Second", actor=OWNER)
    at_second = git.show_file("sample_portal", git.CONFIG_PATH,
                              rev=second["sha"])
    assert b'"category": "Finance"' in at_second


def test_a_grant_is_a_config_change(git):
    """Who granted an entitlement and when is the same class of question as
    who changed a line of code."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.update_app("sample_portal", {"permissions": ["files"]},
                        actor=OWNER)
    org_apps.grant_permission("sample_portal", "files", actor=OWNER)

    assert git.log("sample_portal")[0]["message"] == "Granted permission: files"
    doc = git.show_file("sample_portal", git.CONFIG_PATH)
    assert b'"granted_permissions": [\n    "files"\n  ]' in doc

    org_apps.revoke_permission("sample_portal", "files", actor=OWNER)
    assert git.log("sample_portal")[0]["message"] == "Revoked permission: files"


def test_no_tree_means_no_tree(git):
    """A note edited on a credential record must not sprout an empty repo —
    the tree is opt-in, and one per connection row is pure noise."""
    from neo.domain import org_apps
    org_apps.add_app(
        {"slug": "acme_key", "display_name": "Acme", "kind": "api_key",
         "identity_mode": "org", "category": "Finance"}, created_by=OWNER)
    org_apps.update_app("acme_key", {"note": "a note"}, actor=OWNER)
    assert git.head_sha("acme_key") is None
    assert not git.repo_path("acme_key").exists()


def test_a_caller_cannot_hand_write_the_manifest(git):
    """It is Neo's render of the DB. A hand-written copy would just disagree
    with the record and there would be no way to tell which was true."""
    with pytest.raises(ValueError, match="app record"):
        git.commit_changeset("sample_portal", {git.CONFIG_PATH: b"{}\n"},
                             message="nope", actor=OWNER)


def test_the_manifest_never_carries_a_secret_value(git, tmp_path):
    """A record NAMES its credential; the bytes live in the credentials dir
    and the choke point resolves them at run time."""
    from neo.domain import org_apps
    org_apps.update_app("sample_portal", {"token_file": "clickup_token.json"},
                        actor=OWNER)
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    doc = git.show_file("sample_portal", git.CONFIG_PATH)
    assert b"clickup_token.json" in doc        # the binding, by name
    assert b"secret" not in doc.lower().replace(b"no secret value", b"")


# --- a slug change MOVES the tree -------------------------------------------


def test_rename_moves_the_tree_rather_than_copying_it(git):
    """The failure this prevents: objects copied to the new slug and left
    behind on the old one, so one app has TWO histories that diverge from the
    first commit after the split."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    before = git.head_sha("sample_portal")
    org_apps.add_app(
        {"slug": "opsboard_v2", "display_name": "Sentinel", "kind": "app",
         "identity_mode": "org", "category": "Other"}, created_by=OWNER)

    out = git.rename("sample_portal", "opsboard_v2", actor=OWNER)

    assert out["moved"] is True
    assert git.head_sha("sample_portal") is None          # nothing left behind
    assert git.stats("sample_portal")["objects"] == 0
    assert git.show_file("opsboard_v2", "src/index.ts") == b"run()\n"
    # The ORIGINAL commit came with it — a copy would have started fresh.
    assert before in [c["sha"] for c in git.log("opsboard_v2")]
    assert not git.repo_path("sample_portal").exists()


def test_rename_records_itself_in_the_history(git):
    """The manifest names the slug, so it is wrong the instant one moves."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.add_app(
        {"slug": "opsboard_v2", "display_name": "Sentinel", "kind": "app",
         "identity_mode": "org", "category": "Other"}, created_by=OWNER)
    git.rename("sample_portal", "opsboard_v2", actor=OWNER)

    assert git.log("opsboard_v2")[0]["message"] == (
        "Renamed from sample_portal to opsboard_v2")
    assert b'"slug": "opsboard_v2"' in git.show_file("opsboard_v2", git.CONFIG_PATH)


def test_rename_refuses_to_merge_two_histories(git):
    """Two trees do not have a correct union. Refuse, and say how to resolve
    it, rather than interleaving somebody's commits."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/a.ts": b"a\n"},
                         message="First", actor=OWNER)
    org_apps.add_app(
        {"slug": "opsboard_v2", "display_name": "Sentinel", "kind": "app",
         "identity_mode": "org", "category": "Other"}, created_by=OWNER)
    git.commit_changeset("opsboard_v2", {"src/b.ts": b"b\n"},
                         message="Other", actor=OWNER)

    with pytest.raises(ValueError, match="already has a source tree"):
        git.rename("sample_portal", "opsboard_v2", actor=OWNER)
    assert git.show_file("sample_portal", "src/a.ts") == b"a\n"


def test_rename_survives_a_deleted_working_copy(git):
    """The DB is authoritative; the directory is a cache. A rename that only
    moved the directory would lose everything on the next restore."""
    import shutil as _sh
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.add_app(
        {"slug": "opsboard_v2", "display_name": "Sentinel", "kind": "app",
         "identity_mode": "org", "category": "Other"}, created_by=OWNER)
    _sh.rmtree(git.repo_path("sample_portal"))

    git.rename("sample_portal", "opsboard_v2", actor=OWNER)
    assert git.show_file("opsboard_v2", "src/index.ts") == b"run()\n"


def test_update_app_still_refuses_a_slug_change(git):
    """Why rename() is a primitive and not a hook: there is no rename path in
    org_apps today, so no second tree can appear behind our back."""
    from neo.domain import org_apps
    with pytest.raises(ValueError, match="identifier can't change"):
        org_apps.update_app("sample_portal", {"slug": "opsboard_v2"}, actor=OWNER)


# --- a copy is a SEPARATE tree ----------------------------------------------


def test_copy_forks_a_separate_history(git):
    """A copy is a new app, so it gets its own history starting where the
    original stood — not a shared one, and not a move."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    src_head = git.head_sha("sample_portal")

    org_apps.copy_app("sample_portal", actor=OWNER, new_slug="opsboard_mine")

    assert git.head_sha("sample_portal") == src_head      # original untouched
    assert git.show_file("opsboard_mine", "src/index.ts") == b"run()\n"
    assert git.head_sha("opsboard_mine") != src_head        # separate history
    assert git.log("opsboard_mine")[0]["message"] == (
        f"Forked from sample_portal at {src_head[:12]}")
    assert len(git.log("opsboard_mine")) == 1


def test_the_fork_diverges_from_then_on(git):
    """The point of separate: committing to the copy must not touch the
    original, and vice versa."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"v1\n"},
                         message="First", actor=OWNER)
    org_apps.copy_app("sample_portal", actor=OWNER, new_slug="opsboard_mine")
    git.commit_changeset("opsboard_mine", {"src/index.ts": b"v2\n"},
                         message="Mine", actor=OWNER)

    assert git.show_file("sample_portal", "src/index.ts") == b"v1\n"
    assert git.show_file("opsboard_mine", "src/index.ts") == b"v2\n"
    assert len(git.log("sample_portal")) == 1
    assert len(git.log("opsboard_mine")) == 2


def test_the_copy_gets_its_own_slug_in_the_manifest(git):
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.copy_app("sample_portal", actor=OWNER, new_slug="opsboard_mine")
    assert b'"slug": "opsboard_mine"' in git.show_file("opsboard_mine",
                                                    git.CONFIG_PATH)


def test_a_viewer_copies_the_config_but_not_the_source(git):
    """copy_app only requires that the actor can VIEW the original. Someone
    who cannot manage it must not walk off with its source."""
    from neo.domain import org_apps
    git.commit_changeset("sample_portal", {"src/index.ts": b"run()\n"},
                         message="First", actor=OWNER)
    org_apps.set_visibility("sample_portal", "org", actor=OWNER)

    org_apps.copy_app("sample_portal", actor=OTHER, new_slug="opsboard_theirs")

    assert org_apps.get_spec("opsboard_theirs") is not None   # config copied
    assert git.head_sha("opsboard_theirs") is None            # source did not


def test_the_apps_root_is_read_per_call_not_at_import(git, tmp_path,
                                                      monkeypatch):
    """`update_app` syncs config into the tree, so this module gets imported
    deep inside callers that never meant to touch git. A root frozen at
    import time would point them at the LIVE apps root, which is
    where ensure_repo creates directories."""
    moved = tmp_path / "somewhere-else"
    monkeypatch.setenv("NEO_APPS_ROOT", str(moved))
    assert git.repo_path("sample_portal") == moved / "sample_portal" / "git"
    monkeypatch.delenv("NEO_APPS_ROOT")
    from neo.core import paths
    assert git.repo_path("sample_portal") == (
        paths.apps_root() / "sample_portal" / "git")
