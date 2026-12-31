"""An install run as root works in the app's folder as that folder's owner.

Neo's own account can put a link there or swap a folder at any moment, so root
must not write, delete or change owners there. And Neo must be able to delete
all of it with the app. The change of account is recorded, not real."""
from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest

SLUG = "acme_svc"


@pytest.fixture()
def svc(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    (tmp_path / "apps").mkdir()
    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.core.storage import Store
    Store(tmp_path / "state.db")
    from neo.domain import app_service
    importlib.reload(app_service)
    monkeypatch.setattr(app_service, "UNIT_DIR", tmp_path / "units")
    org_apps.add_app({"slug": SLUG, "display_name": "Acme", "kind": "service",
                      "identity_mode": "org", "start_command": "node x.js"},
                     created_by="blair@example.com")
    monkeypatch.setattr(app_service.app_ui, "list_files", lambda s: [{"path": "sub/x.js"}])
    monkeypatch.setattr(app_service.app_ui, "get_file", lambda s, p: {"content": "x"})
    return app_service


@pytest.fixture()
def as_root(monkeypatch):
    """Pretend to be root, and record as whom each change to a file is made."""
    me, who, done = os.geteuid(), {"uid": 0}, []
    monkeypatch.setattr(os, "geteuid", lambda: who["uid"])
    monkeypatch.setattr(os, "seteuid", lambda u: who.update(uid=u))
    for name in ("setegid", "setgroups"):
        monkeypatch.setattr(os, name, lambda v: None)

    def watch(obj, name):
        real = getattr(obj, name)

        def call(*a, **k):
            done.append((name, who["uid"]))
            return real(*a, **k)
        monkeypatch.setattr(obj, name, call)
    for name in ("replace", "chmod", "mkdir", "unlink", "rmdir", "symlink"):
        watch(os, name)
    watch(Path, "write_bytes")
    import shutil
    watch(shutil, "rmtree")
    monkeypatch.setattr(os, "chown", lambda *a, **k: done.append(("chown", 0)))
    return me, who, done


def test_nothing_is_written_or_deleted_as_root(svc, as_root):
    me, who, done = as_root
    if me == 0:
        pytest.skip("needs an ordinary account")
    svc.export_files(SLUG)
    svc.drop_files(SLUG)
    assert {"replace", "write_bytes", "rmtree", "symlink"} <= {n for n, _ in done}
    assert {u for _, u in done} == {me}
    assert who["uid"] == 0                      # and root again afterwards


def test_an_image_is_not_built_as_root(svc, as_root, monkeypatch):
    from neo.domain import app_image
    me, who, _ = as_root
    if me == 0:
        pytest.skip("needs an ordinary account")
    built = []
    monkeypatch.setattr(app_image, "ensure_image", lambda *a, **k: built.append(who["uid"]))
    svc.ensure_image(SLUG, {"runtime_image": {"x": 1}})
    assert built == [me]


def test_root_is_root_again_after_a_failure(svc, as_root):
    with pytest.raises(OSError):
        with svc._as_folder_owner(SLUG):
            raise OSError("disk full")
    assert as_root[1]["uid"] == 0


def test_folders_an_earlier_install_left_to_root_are_given_back_but_no_file(
        svc, monkeypatch, tmp_path):
    """A file here can be root's own file, moved or linked here by Neo."""
    tree = tmp_path / "apps" / SLUG / "releases" / "1"
    tree.mkdir(parents=True)
    (tree / "file").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (tree / "link").symlink_to(outside)
    given, real = [], os.fstat
    top = os.stat(tmp_path / "apps").st_ino

    class Root:
        def __init__(self, st):
            self.st_uid = st.st_uid if st.st_ino == top else 0
    with monkeypatch.context() as m:
        m.setattr(svc.os, "fstat", lambda fd: Root(real(fd)))
        m.setattr(svc.os, "fchown", lambda fd, u, g: given.append(
            (os.readlink(f"/proc/self/fd/{fd}"), u, g)))
        svc._give_folders_back((SLUG, "absent"), os.getuid(), 7)
        with pytest.raises(ValueError, match="changed while"):   # another's folder now
            svc._give_folders_back((SLUG,), os.getuid() + 1, 7)
    assert sorted(given) == [(str(p), os.getuid(), 7) for p in
                             (tree.parent.parent, tree.parent, tree)]


def test_a_planted_link_is_not_walked(svc, monkeypatch, tmp_path):
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (tmp_path / "apps" / SLUG).symlink_to(outside)
    monkeypatch.setattr(svc.os, "fchown", lambda *a: pytest.fail("changed an owner"))
    svc._give_folders_back((SLUG,), os.getuid(), 7)


def test_root_refuses_an_apps_folder_that_is_a_link(svc, as_root, tmp_path):
    (tmp_path / "apps").rmdir()
    (tmp_path / "apps").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="not a link"):
        svc.export_files(SLUG)


def test_deleting_an_app_takes_its_images_and_artifacts(svc, monkeypatch):
    from neo.domain import app_private_net, org_apps
    monkeypatch.setattr(svc, "take_down", lambda *a: None)
    for d in (app_private_net.artifacts_dir(SLUG), svc.images_root(SLUG)):
        d.mkdir(parents=True)
        (d / "secret.bin").write_text("x")
    org_apps.remove_app(SLUG)
    assert not svc.app_root(SLUG).exists()


def test_taking_a_service_down_keeps_its_artifacts(svc, monkeypatch):
    from neo.domain import app_private_net
    monkeypatch.setattr(svc, "take_down", lambda *a: None)
    d = app_private_net.artifacts_dir(SLUG)
    d.mkdir(parents=True)
    svc.export_files(SLUG)
    svc.remove(SLUG)
    assert d.is_dir() and not svc.releases_root(SLUG).exists()


def test_a_wrong_checksum_does_not_tell_the_right_one(svc):
    import hashlib
    from neo.domain import app_private_net as P
    d = P.artifacts_dir(SLUG)
    d.mkdir(parents=True)
    (d / "a.bin").write_bytes(b"old owner's")
    with pytest.raises(P.ArtifactError, match="does not have the sha256") as e:
        P.AppOverlay(SLUG, {"artifacts": [{"file": "a.bin", "sha256": "0" * 64}]}).check()
    assert hashlib.sha256(b"old owner's").hexdigest() not in str(e.value)


def test_removing_a_service_gives_its_port_back_whatever_happens(svc, as_root, tmp_path, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(svc, "take_down", lambda *a: None)
    org_apps.assign_service_port(SLUG)
    (tmp_path / "apps").rename(tmp_path / "real")
    (tmp_path / "apps").symlink_to(tmp_path / "real")
    svc.remove(SLUG)
    assert org_apps.service_port(SLUG) is None


def test_an_image_built_by_an_earlier_root_install_can_be_kept(svc, monkeypatch, tmp_path):
    """Its folder is Neo's again, its manifest is not: here it is read-only."""
    import io
    import json
    import tarfile
    from neo.domain import app_image as img
    base = tmp_path / "base.tgz"
    with tarfile.open(base, "w:gz") as t:
        t.addfile(tarfile.TarInfo("var/lib/dpkg/status"), io.BytesIO(b""))
    monkeypatch.setattr(img, "fetch_base", lambda *a, **k: {
        "name": "b", "sha256": "0" * 64, "url": "u", "path": base})
    monkeypatch.setattr(img, "load_index", lambda *a, **k: None)
    monkeypatch.setattr(img, "resolve", lambda *a, **k: [])
    want = {"distro": "ubuntu", "suite": "noble", "packages": ["jq"]}
    norm = img.normalize(want)
    iid = img.image_id(norm, "0" * 64, [])
    folder = svc.images_root(SLUG) / iid
    (folder / "rootfs").mkdir(parents=True)
    old = folder / "manifest.json"
    old.write_text(json.dumps({"id": iid, "spec": norm, "overlay": None,
                               "mounts": img.MOUNT_LAYOUT, "built_at": 1}))
    old.chmod(0o444)
    svc.ensure_image(SLUG, {"runtime_image": want})
    assert json.loads(old.read_text())["built_at"] > 1
    assert sorted(p.name for p in folder.iterdir()) == ["manifest.json", "rootfs"]
