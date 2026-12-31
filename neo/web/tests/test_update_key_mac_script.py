"""tools/neo_update_key.pl, driven at a terminal the way a person runs it, and
its signatures checked by the desktop app's own code."""
from __future__ import annotations

import hashlib
import json
import os
import pty
import select
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.release import desktop_local as dl
from neo.release import desktop_manifest as dm
from neo.release import desktop_publish as dp
from neo.web.tests.test_desktop_two_keys_split_publish import C, app, desk, refused
from neo.web.tests.test_neo_release_desktop_local import (  # noqa: F401
    env, fake_build, served)

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tools" / "neo_update_key.pl"
NEEDS = ("perl", "node", "ssh-keygen", "ssh-agent", "ssh-add")
pytestmark = [
    pytest.mark.skipif(any(not shutil.which(t) for t in NEEDS), reason="needs perl, node, ssh"),
    pytest.mark.skipif(os.geteuid() == 0, reason="the script refuses root"),
]
PW = {"current": "throwaway-one-1", "spare": "throwaway-two-2"}


def at_terminal(home, args, answers):
    """Run the script on a terminal; `answers` is [(text to wait for, reply)]."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(shutil.which("perl"), ["perl", str(SCRIPT), *map(str, args)],
                  {"PATH": os.environ["PATH"], "HOME": str(home), "TERM": "dumb"})
    out, seen, todo = b"", 0, list(answers)
    watch = select.poll()       # select() cannot take a descriptor above 1023
    watch.register(fd, select.POLLIN)
    while True:
        if not watch.poll(60_000):
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            raise AssertionError("no answer: " + out.decode(errors="replace"))
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
        while todo and (at := out.find(todo[0][0].encode(), seen)) >= 0:
            seen = at + len(todo[0][0])
            os.write(fd, todo.pop(0)[1].encode() + b"\n")
    os.close(fd)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    return code, out.decode(errors="replace")


def twice(pw):
    return [("passphrase", pw), ("again", pw)]


@pytest.fixture(scope="module")
def mac(tmp_path_factory):
    home = tmp_path_factory.mktemp("mac")
    code, out = at_terminal(home, ["create"], twice(PW["current"]) + twice(PW["spare"]))
    assert code == 0, out
    return home, out


def keys_dir(home):
    return home / ".neo-update-keys"


def pem(home, which):
    return (keys_dir(home) / {"current": "update_pubkey.pem",
                              "spare": "update_pubkey_spare.pem"}[which]).read_text()


def keyed(root, home, ver="0.9.0"):
    """An unsigned build whose list names this Mac's two keys."""
    d = fake_build(root / f"b{ver}", ver)
    dm.pin_files(d)
    dm.add_keys(desk(root / f"k{ver}", pem(home, "current"), pem(home, "spare")), d)
    return d


def sign(home, *lists, which="current", ver="0.9.0", pw=None):
    args = ["sign", *(["--spare"] if which == "spare" else []), *lists]
    return at_terminal(home, args, [("type the version", ver)] * len(lists)
                       + [("passphrase", pw or PW[which])])


def test_create_makes_two_protected_keys_and_says_no_secret(mac):
    home, out = mac
    d = keys_dir(home)
    assert d.stat().st_mode & 0o777 == 0o700
    for which in PW:
        private = d / which
        assert private.stat().st_mode & 0o777 == 0o600
        body = private.read_text()
        assert not any(ln in out for ln in body.splitlines())
        assert PW[which] not in out
        # neither key opens without its password
        assert subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", private],
                              capture_output=True).returncode != 0
    a, b = dm.pinned_keys(desk(home / "desk", pem(home, "current"), pem(home, "spare")))
    assert a != b and dp.fingerprint(a) in out and dp.fingerprint(b) in out


def test_the_public_files_are_what_ssh_keygen_made(mac):
    """Checked by a second implementation, not by the script's own arithmetic."""
    from cryptography.hazmat.primitives import serialization as ser
    home, _ = mac
    for which in PW:
        k = ser.load_ssh_public_key((keys_dir(home) / f"{which}.pub").read_bytes())
        assert k.public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo).decode() \
            == pem(home, which)


def test_create_never_touches_existing_keys(mac):
    home, _ = mac
    before = {p.name: p.read_bytes() for p in keys_dir(home).iterdir()}
    code, out = at_terminal(home, ["create"], [])
    assert code == 1 and "already exists" in out
    assert {p.name: p.read_bytes() for p in keys_dir(home).iterdir()} == before


def test_a_key_without_a_password_is_not_kept(tmp_path):
    code, out = at_terminal(tmp_path, ["create"], twice(""))
    assert code == 1 and "needs a password" in out
    assert not keys_dir(tmp_path).exists()


def test_stopping_at_the_second_key_keeps_nothing(tmp_path):
    code, out = at_terminal(tmp_path, ["create"], twice(PW["current"]) + twice(""))
    assert code == 1 and not keys_dir(tmp_path).exists()


@pytest.mark.parametrize("which", list(PW))
def test_end_to_end_what_it_signs_the_app_accepts(env, mac, which):
    home, _ = mac
    d, dest = keyed(env, home), served(env)
    raw = (d / "manifest.json").read_bytes()
    with pytest.raises(dl.WaitingForSignature):
        dl.install(d, dest)
    code, out = sign(home, d / "manifest.json", which=which)
    assert code == 0, out
    assert (d / "manifest.json").read_bytes() == raw
    # it showed the version, the list's own hash and every file's hash
    assert "0.9.0" in out and hashlib.sha256(raw).hexdigest() in out
    for name, e in json.loads(raw)["files"].items():
        assert f"{e['sha256']}  {name}" in out
    assert PW[which] not in out
    assert dl.install(d, dest)["state"] == "updated"

    live, sig = (dest / "manifest.json").read_text(), (dest / "manifest.json.sig").read_text()
    got = app(env, {"live": {"raw": live, "sig": sig},
                    "altered": {"raw": live.replace("0.9.0", "0.9.9"), "sig": sig},
                    "stranger": {"raw": live, "sig": C.sign(live.encode())},
                    "unsigned": {"raw": live, "sig": None}},
              pem(home, "current"), pem(home, "spare"))
    assert got["live"]["v"] == "0.9.0"
    assert all(refused(got[k]) for k in ("altered", "stranger", "unsigned"))


def test_two_lists_of_one_release_take_one_password(env, mac):
    home, _ = mac
    a, b = keyed(env / "1", home), keyed(env / "2", home)
    m = json.loads((b / "manifest.json").read_text())
    (b / "manifest.json").write_text(json.dumps(m, indent=1))
    code, out = sign(home, a / "manifest.json", b / "manifest.json")
    assert code == 0, out
    assert (a / "manifest.json.sig").read_text() != (b / "manifest.json.sig").read_text()
    for n, d in enumerate((a, b), 1):  # each shown, then confirmed, before the password
        shown = out.index(hashlib.sha256((d / "manifest.json").read_bytes()).hexdigest())
        assert shown < out.index(f"list {n} of 2") < out.index("passphrase")
    assert out.index("list 1 of 2") < shown
    assert dp.check(a)["required"] and dp.check(b)["required"]


@pytest.mark.parametrize("second", ["no", "", "0.9"])
def test_a_no_to_the_second_list_signs_neither(env, mac, second):
    home, _ = mac
    a = keyed(env, home)
    b = env / "own.json"
    b.write_text((a / "manifest.json").read_text() + "\n")
    code, out = at_terminal(home, ["sign", a / "manifest.json", b],
                            [("type the version", "0.9.0"), ("type the version", second)])
    assert code == 1 and "nothing was signed" in out and "passphrase" not in out
    assert not list(env.rglob("*.sig"))


def test_the_same_list_twice_is_noticed(env, mac):
    """Someone who saved one file twice would think both builds are signed."""
    home, _ = mac
    a = keyed(env, home)
    b = env / "own.json"
    b.write_bytes((a / "manifest.json").read_bytes())
    code, out = at_terminal(home, ["sign", a / "manifest.json", b],
                            [("type the version", "0.9.0")])
    assert code == 1 and "the same list as" in out and not list(env.rglob("*.sig"))


def test_wrong_answers_sign_nothing(env, mac):
    home, _ = mac
    d = keyed(env, home)
    code, out = sign(home, d / "manifest.json", ver="yes")
    assert code == 1 and "nothing was signed" in out
    code, out = at_terminal(home, ["sign", d / "manifest.json"],
                            [("type the version", "0.9.0"), ("passphrase", "wrong"),
                             ("try again", "")])
    assert code == 1 and "nothing was signed" in out
    assert not (d / "manifest.json.sig").exists()


@pytest.mark.parametrize("change, says", [
    (lambda m: m.update(update_keys=[C.raw]), "does not name this key"),
    (lambda m: m.pop("update_keys"), "does not name this key"),
    (lambda m: m.update(version="0.9.0\x1b[2J"), "no plain version"),
    (lambda m: m["mac"].update(version="0.8.0"), "two different versions"),
    (lambda m: m["mac"].update(x64="/static/desktop/Neo-other.zip"), "does not list"),
    (lambda m: m["mac"].update(x64="https://evil.test/Neo.zip"), "does not list"),
    (lambda m: m["files"].update({"Neo-\x1b[1A.zip": {"sha256": "0" * 64, "size": 1}}), "odd name"),
    (lambda m: m["files"]["Neo-Setup.exe"].update(sha256="abc"), "odd name"),
    (lambda m: m.update(files={}), "lists no files"),
])
def test_an_odd_list_is_refused_before_any_password(env, mac, change, says):
    home, _ = mac
    p = keyed(env, home) / "manifest.json"
    m = json.loads(p.read_text())
    change(m)
    p.write_text(json.dumps(m))
    code, out = at_terminal(home, ["sign", p], [])
    assert code == 1 and says in out and "\x1b" not in out
    assert not p.with_name("manifest.json.sig").exists()


def test_no_agent_or_temporary_folder_is_left(env, mac):
    home, _ = mac
    before = set(Path("/tmp").glob("neo-sign.*"))
    assert sign(home, keyed(env, home) / "manifest.json")[0] == 0
    assert set(Path("/tmp").glob("neo-sign.*")) <= before
    left = subprocess.run(["pgrep", "-u", str(os.geteuid()), "-f", "ssh-agent -D -t 300 -a"],
                          capture_output=True, text=True).stdout
    assert left == ""


def test_a_key_back_from_a_usb_stick_still_signs(env, mac, tmp_path):
    """Such a stick keeps no permissions, and ssh-add ignores an open key."""
    home, _ = mac
    a = keyed(env, home)
    back = tmp_path / "newmac"
    shutil.copytree(keys_dir(home), keys_dir(back))
    for p in keys_dir(back).iterdir():
        p.chmod(0o755)
    code, out = sign(back, a / "manifest.json")
    assert code == 0, out
    assert (keys_dir(back) / "current").stat().st_mode & 0o777 == 0o600
    assert dp.check(a)["required"]


@pytest.mark.parametrize("what", ["file", "folder"])
def test_a_folder_terminal_may_not_use_is_explained(env, mac, what):
    home, _ = mac
    folder = env / "Downloads"
    folder.mkdir()
    lst = folder / "manifest.json"
    lst.write_text("{}")
    shut = lst if what == "file" else folder
    shut.chmod(0)
    try:
        code, out = at_terminal(home, ["sign", lst], [])
    finally:
        shut.chmod(0o700)
    assert code == 1 and "Privacy & Security > Files & Folders" in out


def test_every_key_the_apps_will_trust_is_shown(env, mac):
    home, _ = mac
    a = keyed(env, home)
    m = json.loads((a / "manifest.json").read_text())
    m["update_keys"][1] = C.raw
    (a / "manifest.json").write_text(json.dumps(m))
    code, out = at_terminal(home, ["sign", a / "manifest.json"], [("type the version", "no")])
    assert code == 1
    assert f"{dp.fingerprint(m['update_keys'][0])}  (the key you are signing with)" in out
    assert f"{dp.fingerprint(C.raw)}  NOT ONE OF YOUR KEYS" in out


def test_an_answer_typed_ahead_does_not_confirm_the_second_list(env, mac):
    home, _ = mac
    a = keyed(env, home)
    b = env / "own.json"
    b.write_text((a / "manifest.json").read_text() + "\n")
    code, out = at_terminal(home, ["sign", a / "manifest.json", b],
                            [("type the version", "0.9.0\n0.9.0"), ("list 2 of 2", "no")])
    assert code == 1 and "nothing was signed" in out and not list(env.rglob("*.sig"))


@pytest.mark.parametrize("which", ["current", "spare"])
@pytest.mark.parametrize("junk", ["", "junk\n", "ssh-ed25519 AAAA\n"])
def test_a_damaged_other_key_does_not_stop_this_one(env, mac, tmp_path, which, junk):
    home, _ = mac
    a = keyed(env, home)
    copy = tmp_path / "copy"
    shutil.copytree(keys_dir(home), keys_dir(copy))
    (keys_dir(copy) / {"current": "spare.pub", "spare": "current.pub"}[which]).write_text(junk)
    code, out = sign(copy, a / "manifest.json", which=which)
    assert code == 0, out
    assert dp.check(a)["required"]


@pytest.mark.parametrize("odd", ["\x1b[2K\r", "\x1b[8m", "\n", "\x7f", "\u009b2K", "\u202e", "\u2066", " " * 40, "\u00a0" * 3, "\u2800" * 3, "\u3164" * 3,
                                 " \u200c " * 2],
                         ids=["erase line", "hide", "new line", "delete", "c1", "right to left", "isolate", "padding",
                              "wide padding", "braille blank", "hangul blank", "joined padding"])
@pytest.mark.parametrize("place", ["file", "folder"])
def test_a_path_that_could_change_what_the_window_shows_is_refused(mac, tmp_path, odd, place):
    """`sign ~/Downloads/*.json` hands over whatever a download was called."""
    home, _ = mac
    d = tmp_path / (f"a{odd}b" if place == "folder" else "plain")
    d.mkdir()
    odd_one = d / (f"list{odd}.json" if place == "file" else "list.json")
    shutil.copy(keyed(tmp_path, home) / "manifest.json", odd_one)
    code, out = sign(home, odd_one)
    assert code == 1 and "odd character" in out, out
    shown = out.replace("\r\n", "\n")
    assert f"list{odd}" not in shown and f"a{odd}b" not in shown, repr(out)
    assert "type the version" not in out and not list(d.glob("*.sig"))


@pytest.mark.parametrize("name", [
    "T\u00e9l\u00e9chargements \u65e5\u672c (1)", "Te\u0301le\u0301chargements", "\u0646\u0627\u0645\u0647\u200c\u0647\u0627",
    "\U0001f468\u200d\U0001f469\u200d\U0001f467", "my  own \u2013 list"],
    ids=["composed", "as macOS splits accents", "joiner", "emoji", "two spaces"])
def test_an_ordinary_name_in_any_language_still_signs(mac, tmp_path, name):
    home, _ = mac
    d = tmp_path / name
    d.mkdir()
    f = d / f"{name}.json"
    shutil.copy(keyed(tmp_path, home) / "manifest.json", f)
    code, out = sign(home, f)
    assert code == 0 and Path(f"{f}.sig").is_file(), out
