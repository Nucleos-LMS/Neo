"""Settings > Releases > Signing key: an ed25519 key made in-process, held in
the vault (org-owned), never on disk in the clear; encrypted backup served
once; rotation with both public keys announced during the overlap.

Every test runs against a throwaway vault (its own master key in tmp_path) and
a temp data dir: no real vault secret, no DB, no network.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import job as rj  # noqa: E402
from neo.release import keystore as ks  # noqa: E402
from neo.release import signing  # noqa: E402
import neo_release  # noqa: E402
import neo.web.routes.neo_releases as nrr  # noqa: E402

ADMIN = "alex@example.com"
PASS = "correct horse battery staple"


@pytest.fixture()
def box(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    os.chmod(creds / "vault_master.key", 0o600)
    (creds / "vault_enabled.flag").write_text("")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_USER", "nobody-neo-test")
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    for k in ("NEO_SIGNING_KEY_LABEL", "NEO_PUBLISHER_KEYRING", "NEO_FEED_DIR",
              "NEO_RELEASE_OUT", "NEO_PUBLISHER_JOBS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ks, "SCRYPT_N", 2 ** 12)  # fast; the blob records n
    return tmp_path


def _vault():
    from neo.core import vault
    return vault


def _plaintext_files(root: Path):
    for f in root.rglob("*"):
        if f.is_file() and f.name not in ("vault_store.enc", "vault_master.key"):
            yield f


# ---------------------------------------------------------------- keystore

def test_generate_puts_key_only_in_the_vault_org_owned(box):
    st = ks.generate(ADMIN)
    a = st["active"]
    assert a["fingerprint"].startswith("ed25519:")
    assert "PUBLIC KEY" in a["public_key"] and a["created_by"] == ADMIN
    assert "PRIVATE" not in json.dumps(st)
    notes = _vault().list_entries(kind="note")
    assert len(notes) == 1 and notes[0]["owner"] == ks.KEY_OWNER
    assert notes[0]["label"] == ks.DEFAULT_KEY_LABEL
    # no clear private key anywhere on disk (keyring, audit, ...)
    for f in _plaintext_files(box):
        assert b"PRIVATE KEY" not in f.read_bytes(), f
    # and the key the vault holds IS the advertised one
    key = ks.load_signing_key()
    assert signing.fingerprint(signing.public_pem(key.public_key())) == a["fingerprint"]
    assert ks.read_audit()[0]["action"] == "generate"
    with pytest.raises(ks.KeystoreError, match="rotation"):
        ks.generate(ADMIN)


def test_a_members_personal_note_with_the_label_is_ignored(box):
    k = signing.Ed25519PrivateKey.generate()
    _vault().add_entry(ks.DEFAULT_KEY_LABEL, "note", note=ks._private_pem(k),
                       owner="mallory@example.com")
    assert ks.find_entry(ks.DEFAULT_KEY_LABEL) is None
    assert rj.signing_key_entry() is None
    st = ks.generate(ADMIN)
    assert st["active"]["fingerprint"] != signing.fingerprint(signing.public_pem(k.public_key()))
    assert ks.find_entry(ks.DEFAULT_KEY_LABEL)["owner"] == ks.KEY_OWNER


def test_legacy_unowned_key_is_adopted_into_the_keyring(box):
    k = signing.Ed25519PrivateKey.generate()
    _vault().add_entry(ks.DEFAULT_KEY_LABEL, "note", note=ks._private_pem(k))
    st = ks.status()
    assert st["active"]["fingerprint"] == signing.fingerprint(signing.public_pem(k.public_key()))


def test_status_without_a_vault_is_neutral(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    st = ks.status()
    assert st["vault_provisioned"] is False and st["active"] is None
    with pytest.raises(ks.KeystoreError):
        ks.generate(ADMIN)


def test_backup_roundtrip_once_then_on_purpose(box):
    ks.generate(ADMIN)
    with pytest.raises(ks.KeystoreError, match="at least"):
        ks.backup("short", ADMIN)
    blob, fp = ks.backup(PASS, ADMIN)
    assert b"PRIVATE KEY" not in blob
    d = json.loads(blob)
    assert d["kdf"] == "scrypt" and d["cipher"] == "aes-256-gcm" and d["fingerprint"] == fp
    pem = ks.decrypt_backup(blob, PASS)
    assert b"PRIVATE KEY" in pem
    with pytest.raises(ks.KeystoreError, match="wrong passphrase"):
        ks.decrypt_backup(blob, PASS + "!")
    tampered = dict(d, fingerprint="ed25519:0000000000000000")
    with pytest.raises(ks.KeystoreError):
        ks.decrypt_backup(json.dumps(tampered).encode(), PASS)
    with pytest.raises(ks.KeystoreError, match="already downloaded"):
        ks.backup(PASS, ADMIN)
    ks.backup(PASS, ADMIN, confirm_again=True)
    acts = [a["action"] for a in ks.read_audit()]
    assert acts.count("backup_download") == 2
    assert ks.status()["active"]["backup_downloaded_by"] == ADMIN


def _break(p: Path):
    """Make ``p`` unwritable for anyone, root included: a directory sits there."""
    if p.exists():
        p.rename(p.with_name(p.name + ".kept"))
    p.mkdir()


def _mend(p: Path):
    p.rmdir()
    kept = p.with_name(p.name + ".kept")
    if kept.exists():
        kept.rename(p)


def test_backup_that_cannot_be_logged_is_not_stamped_as_downloaded(box):
    ks.generate(ADMIN)
    _break(ks.audit_path())
    with pytest.raises(ks.KeystoreError, match="activity log .* no backup was made") as e:
        ks.backup(PASS, ADMIN)
    assert str(box) not in str(e.value) and PASS not in str(e.value)
    assert ks.status()["active"]["backup_downloaded_at"] is None
    _mend(ks.audit_path())
    blob, _ = ks.backup(PASS, ADMIN)  # no "make another copy" needed: none was made
    assert ks.decrypt_backup(blob, PASS)
    assert ks.status()["active"]["backup_downloaded_at"]


def test_backup_whose_stamp_cannot_be_saved_says_so_and_is_logged_as_failed(box):
    ks.generate(ADMIN)
    _break(ks.keyring_path().with_name(f".{ks.keyring_path().name}.tmp"))
    with pytest.raises(ks.KeystoreError, match="list of signing keys .* no backup was made") as e:
        ks.backup(PASS, ADMIN)
    assert str(box) not in str(e.value)
    assert ks.status()["active"]["backup_downloaded_at"] is None
    assert ks.read_audit()[0]["action"] == "backup_failed"


@pytest.mark.parametrize("op", ["generate", "start_rotation", "cancel_rotation", "finish_rotation"])
def test_a_key_action_that_cannot_be_logged_changes_nothing(box, monkeypatch, op):
    monkeypatch.setattr(ks, "INSTALLS_TAKE_THE_NEXT_KEY", True)
    if op != "generate":
        ks.generate(ADMIN)
    if op in ("cancel_rotation", "finish_rotation"):
        ks.start_rotation(ADMIN)
    before = (_vault().list_entries(kind="note"), ks.status())
    ks.audit_path().parent.mkdir(parents=True, exist_ok=True)
    _break(ks.audit_path())
    with pytest.raises(ks.KeystoreError, match="activity log .* nothing was changed"):
        getattr(ks, op)(ADMIN)
    assert (_vault().list_entries(kind="note"), ks.status()) == before


def test_default_scrypt_cost_is_strong():
    import importlib
    assert importlib.reload(ks).SCRYPT_N >= 2 ** 17


def test_rotation_overlap_announces_both_then_retires_old(box, monkeypatch):
    ks.generate(ADMIN)
    old = ks.status()["active"]
    st = ks.start_rotation(ADMIN)
    new = st["next"]
    assert new and new["fingerprint"] != old["fingerprint"]
    with pytest.raises(ks.KeystoreError, match="already in progress"):
        ks.start_rotation(ADMIN)
    # during the overlap the OLD key signs and both are announced
    signer = ks.load_signing_key()
    assert signing.fingerprint(signing.public_pem(signer.public_key())) == old["fingerprint"]
    ann = neo_release.announce_list(signer, ks.announced_keys())
    assert [(k["fingerprint"], k["status"]) for k in ann] == [
        (old["fingerprint"], "active"), (new["fingerprint"], "next")]

    # no installed server takes the new key yet: finishing would cut them all off
    with pytest.raises(ks.KeystoreError, match="not possible yet"):
        ks.finish_rotation(ADMIN)
    assert ks.status()["active"]["fingerprint"] == old["fingerprint"]
    assert ks.find_entry(ks.DEFAULT_KEY_LABEL) and ks.status()["next"]

    monkeypatch.setattr(ks, "INSTALLS_TAKE_THE_NEXT_KEY", True)
    st = ks.finish_rotation(ADMIN)
    assert st["active"]["fingerprint"] == new["fingerprint"] and st["next"] is None
    assert [r["fingerprint"] for r in st["retired"]] == [old["fingerprint"]]
    notes = _vault().list_entries(kind="note")
    assert len(notes) == 1 and notes[0]["label"] == ks.DEFAULT_KEY_LABEL  # old private key gone
    signer = ks.load_signing_key()
    assert signing.fingerprint(signing.public_pem(signer.public_key())) == new["fingerprint"]
    # the retired key is still announced for the grace window, then dropped
    fps = {k["fingerprint"]: k["status"] for k in ks.announced_keys()}
    assert fps == {new["fingerprint"]: "active", old["fingerprint"]: "retired"}
    later = ks._now() + (ks.RETIRED_ANNOUNCE_DAYS + 1) * 86400
    assert [k["fingerprint"] for k in ks.announced_keys(later)] == [new["fingerprint"]]
    assert [a["action"] for a in ks.read_audit()][:2] == ["rotation_finish", "rotation_start"]


def test_finish_rotation_completes_after_a_crash_halfway(box):
    ks.generate(ADMIN)
    ks.start_rotation(ADMIN)
    new_fp = ks.status()["next"]["fingerprint"]
    _vault().delete_entry(ks.find_entry(ks.DEFAULT_KEY_LABEL)["id"])  # crashed after delete
    st = ks.finish_rotation(ADMIN)
    assert st["active"]["fingerprint"] == new_fp


def test_cancel_rotation_drops_next(box):
    ks.generate(ADMIN)
    ks.start_rotation(ADMIN)
    st = ks.cancel_rotation(ADMIN)
    assert st["next"] is None and len(_vault().list_entries(kind="note")) == 1
    with pytest.raises(ks.KeystoreError):
        ks.finish_rotation(ADMIN)


# ---------------------------------------------------------------- CLI

def _cli(*args, env_extra=None, **kw):
    env = {k: v for k, v in os.environ.items()}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "neo_release.py"), *args],
                          capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
                          timeout=120, **kw)


def test_cli_decrypt_backup_restores_a_0600_key(box):
    ks.generate(ADMIN)
    blob, fp = ks.backup(PASS, ADMIN)
    bf = box / "b.json"
    bf.write_bytes(blob)
    out = box / "restored.key"
    p = _cli("decrypt-backup", str(bf), "--out", str(out),
             env_extra={"NEO_BACKUP_PASSPHRASE": PASS})
    assert p.returncode == 0, p.stdout + p.stderr
    res = json.loads(p.stdout)
    assert res["fingerprint"] == fp and "PRIVATE" not in p.stdout
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert signing.load_private_key(out)  # loads as a CI key file
    again = _cli("decrypt-backup", str(bf), "--out", str(out),
                 env_extra={"NEO_BACKUP_PASSPHRASE": PASS})
    assert again.returncode != 0  # never overwrites
    bad = _cli("decrypt-backup", str(bf), "--out", str(box / "x.key"),
               env_extra={"NEO_BACKUP_PASSPHRASE": "wrong passphrase!!"})
    assert bad.returncode == 3 and "wrong passphrase" in bad.stdout


def test_load_key_from_vault_and_from_file(box):
    ks.generate(ADMIN)
    k = neo_release.load_key("vault:" + ks.DEFAULT_KEY_LABEL)
    assert signing.fingerprint(signing.public_pem(k.public_key())) == ks.status()["active"]["fingerprint"]
    with pytest.raises(neo_release.ReleaseError, match="no signing key"):
        neo_release.load_key("vault:nope")
    files = signing.generate_keypair(box / "ci")
    assert neo_release.load_key(files["private_key"])


def test_announce_list_drops_mismatched_or_duplicate_keys(box):
    k = signing.Ed25519PrivateKey.generate()
    other = signing.Ed25519PrivateKey.generate()
    opem = signing.public_pem(other.public_key()).decode()
    ofp = signing.fingerprint(opem.encode())
    out = neo_release.announce_list(k, [
        {"fingerprint": "ed25519:ffffffffffffffff", "public_key": opem, "status": "next"},
        {"fingerprint": ofp, "public_key": opem, "status": "next"},
        {"fingerprint": ofp, "public_key": opem, "status": "next"},
        {"public_key": "garbage"},
    ])
    assert [x["fingerprint"] for x in out][1:] == [ofp]


# ---------------------------------------------------------------- routes

@pytest.fixture()
def api(box, monkeypatch):
    state = {"enabled": True, "role": "super_admin"}
    monkeypatch.setattr(rj, "publisher_enabled", lambda: state["enabled"])

    def fake_super(request):
        if state["role"] != "super_admin":
            return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
        return {"email": ADMIN}, None
    monkeypatch.setattr(nrr, "_require_super", fake_super)
    app = FastAPI()
    nrr.register_router(app)
    state["c"] = TestClient(app)
    return state


def test_key_routes_are_super_admin_and_publisher_only(api):
    c = api["c"]
    api["role"] = "member"
    assert c.get("/api/neo/releases/key").status_code == 403
    assert c.post("/api/neo/releases/key/generate").status_code == 403
    api["role"] = "super_admin"
    api["enabled"] = False
    for m, path in (("get", "/key"), ("post", "/key/generate"), ("get", "/key/public"),
                    ("post", "/key/backup"), ("post", "/key/rotate/start"),
                    ("post", "/key/rotate/finish")):
        assert getattr(c, m)("/api/neo/releases" + path).status_code == 404, path
    assert _vault().list_entries() == []


def test_key_routes_end_to_end(api, monkeypatch):
    c = api["c"]
    r = c.get("/api/neo/releases/key")
    assert r.status_code == 200 and r.json()["key"]["active"] is None
    r = c.post("/api/neo/releases/key/generate")
    assert r.status_code == 200 and "PRIVATE" not in r.text
    fp = r.json()["key"]["active"]["fingerprint"]
    assert c.post("/api/neo/releases/key/generate").status_code == 409
    gates = c.get("/api/neo/releases").json()["gates"]
    assert gates["signing_key_present"] and gates["ready"]

    r = c.get("/api/neo/releases/key/public")
    assert r.status_code == 200 and "BEGIN PUBLIC KEY" in r.text
    assert r.headers["x-key-fingerprint"] == fp and "attachment" in r.headers["content-disposition"]

    assert c.post("/api/neo/releases/key/backup", json={"passphrase": "short"}).status_code == 409
    r = c.post("/api/neo/releases/key/backup", json={"passphrase": PASS})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "PRIVATE" not in r.text
    assert ks.decrypt_backup(r.content, PASS)
    r2 = c.post("/api/neo/releases/key/backup", json={"passphrase": PASS})
    assert r2.status_code == 409 and r2.json()["error"] == "already_downloaded"
    assert c.post("/api/neo/releases/key/backup",
                  json={"passphrase": PASS, "confirm_again": True}).status_code == 200

    r = c.post("/api/neo/releases/key/rotate/start")
    assert r.status_code == 200 and r.json()["key"]["next"]
    assert c.get("/api/neo/releases/key/public?which=next").status_code == 200
    r = c.post("/api/neo/releases/key/rotate/finish")
    assert r.status_code == 409 and "not possible yet" in r.text
    monkeypatch.setattr(ks, "INSTALLS_TAKE_THE_NEXT_KEY", True)
    r = c.post("/api/neo/releases/key/rotate/finish")
    k = r.json()["key"]
    assert k["retired"][0]["fingerprint"] == fp and k["active"]["fingerprint"] != fp
    acts = [a["action"] for a in r.json()["audit"]]
    assert acts[:2] == ["rotation_finish", "rotation_start"] and "backup_download" in acts


def test_backup_route_names_the_unwritable_log_and_no_path(api, box):
    c = api["c"]
    c.post("/api/neo/releases/key/generate")
    _break(ks.audit_path())
    r = c.post("/api/neo/releases/key/backup", json={"passphrase": PASS})
    assert r.status_code == 409 and r.json()["error"] == "refused"
    assert r.json()["detail"] == ("The activity log on this server cannot be written, "
                                  "so no backup was made")
    assert str(box) not in r.text and PASS not in r.text
    assert c.get("/api/neo/releases/key").json()["key"]["active"]["backup_downloaded_at"] is None


def test_build_refuses_without_a_leak_roster(tmp_path, monkeypatch):
    """With a roster-reading scanner, an unset/empty roster stops the build
    before anything is exported — unless the exception is explicit."""
    monkeypatch.setattr(neo_release.neo_leakcheck, "load_roster", lambda *a, **k: None,
                        raising=False)
    assert neo_release.roster_loaded() is False
    # The publisher path (--require-roster) refuses; a self-build with no
    # roster file anywhere is covered in test_selfhost_installer_gaps.py.
    with pytest.raises(neo_release.ReleaseError, match="no leak roster"):
        neo_release.build(repo=tmp_path, ref="HEAD", version="2026.01.02.1",
                          channel="beta", out_dir=tmp_path / "out", unsigned=True,
                          require_roster=True)
    assert not (tmp_path / "out").exists()
    monkeypatch.setattr(neo_release.neo_leakcheck, "load_roster", lambda *a, **k: [],
                        raising=False)
    assert neo_release.roster_loaded() is False
    monkeypatch.setattr(neo_release.neo_leakcheck, "load_roster",
                        lambda *a, **k: ["person: Alex Example"], raising=False)
    assert neo_release.roster_loaded() is True
    # explicit exception: gets past the roster check (fails later on the
    # empty, non-git repo — a different error)
    monkeypatch.setattr(neo_release.neo_leakcheck, "load_roster", lambda *a, **k: None,
                        raising=False)
    with pytest.raises(Exception) as e:
        neo_release.build(repo=tmp_path, ref="HEAD", version="2026.01.02.1",
                          channel="beta", out_dir=tmp_path / "out", unsigned=True,
                          allow_no_roster=True)
    assert "no leak roster" not in str(e.value)
