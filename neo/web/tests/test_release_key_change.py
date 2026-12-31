"""A public release must stay updatable from the last one: its apps' built-in
update keys are compared with the last release's, by the release tool before a
channel moves and by the release job before anything is built.

Every key here is made for the test and thrown away.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3]
for _p in (str(SRC), str(SRC / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import neo_release as nr  # noqa: E402
from neo.release import desktop_publish as dp  # noqa: E402
from neo.release import job as rj  # noqa: E402
from neo.release import signing  # noqa: E402
from neo.web.tests.test_desktop_two_keys_split_publish import A, B, C, Key  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "_keys_harness", Path(__file__).with_name("test_release_job_update_keys.py"))
jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(jobs)
box, keyed, cut = jobs.box, jobs.keyed, jobs.cut

SETTING = "NEO_DESKTOP_UPDATE_KEY_CHANGE"
D = Key()
AB_TO_BC = f"drop:{dp.fingerprint(A.raw)},add:{dp.fingerprint(C.raw)}"


@pytest.fixture(autouse=True)
def _no_setting(monkeypatch):
    monkeypatch.delenv(SETTING, raising=False)


@pytest.fixture(scope="module")
def pubkey(tmp_path_factory):
    d = tmp_path_factory.mktemp("publisher")
    signing.generate_keypair(d, "publisher")
    return signing.load_private_key(d / "publisher.key")


class Feed:
    def __init__(self, tmp: Path, key):
        self.out, self.feed, self.key = tmp / "out", tmp / "feed", key
        self.out.mkdir()

    def make(self, ver: str, keys=(), signer=None, apps=True, listed=None,
             root="neo/web") -> None:
        """A signed package for ``ver`` whose apps have ``keys`` built in."""
        files = {"VERSION": ver.encode()}
        if apps:
            m = {"version": "0.9.0", "files": {}}
            if keys:
                m["update_keys"] = [k.raw for k in keys]
            raw = json.dumps(m).encode() if listed is None else listed
            files[f"{root}/static/desktop/manifest.json"] = raw
            if keys:
                files[f"{root}/static/desktop/manifest.json.sig"] = \
                    (signer or keys[0]).sign(raw).encode()
        mf = {"version": ver, "source_sha": "a" * 40,
              "desktop": {"version": "0.9.0", "files": ["manifest.json"]} if apps else None,
              "files_sha256": {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}}
        art = self.out / f"neo-{ver}.tar.gz"
        with tarfile.open(art, "w:gz") as t:
            for n, b in {**files, "MANIFEST.json": json.dumps(mf).encode()}.items():
                i = tarfile.TarInfo(f"neo-{ver}/{n}")
                i.size = len(b)
                t.addfile(i, io.BytesIO(b))
        (self.out / f"neo-{ver}.manifest.json").write_text(json.dumps(mf))
        signing.sign_file(self.key, art)

    def publish(self, ver, channel="stable", **kw):
        return nr.publish(version=ver, channel=channel, key=self.key, artifacts=self.out,
                          feed=self.feed, skip_beta=True, **kw)

    def release(self, ver, *keys, channel="stable", signer=None, **kw):
        self.make(ver, keys, signer, **{k: kw.pop(k) for k in ("apps", "listed", "root") if k in kw})
        return self.publish(ver, channel, **kw)

    def at(self, channel="stable"):
        return (nr.read_channel(self.feed, channel) or {}).get("version")

    def files(self):
        return {str(p.relative_to(self.feed)): p.read_bytes()
                for p in sorted(self.feed.rglob("*")) if p.is_file()}


@pytest.fixture()
def feed(tmp_path, pubkey):
    return Feed(tmp_path, pubkey)


def refuse(feed, ver, *keys, match, **kw):
    before = feed.files()
    with pytest.raises(nr.ReleaseError, match=match) as e:
        feed.release(ver, *keys, **kw)
    assert feed.files() == before, "a refused release must leave the feed alone"
    return str(e.value)


# ---------------------------------------------- the release tool: refused

@pytest.mark.parametrize("new", [(C,), (C, D), ()], ids=["other", "two others", "none"])
@pytest.mark.parametrize("named", [False, True])
def test_no_key_in_common_is_refused_whatever_is_set(feed, monkeypatch, new, named):
    feed.release("2026.1.1.1", A, B)
    if named:
        monkeypatch.setenv(SETTING, ",".join(
            [f"drop:{dp.fingerprint(k.raw)}" for k in (A, B)]
            + [f"add:{dp.fingerprint(k.raw)}" for k in new]))
    refuse(feed, "2026.1.1.2", *new, match="by hand")


@pytest.mark.parametrize("new", [(A,), (B,), (A, C), (B, C), (C, A)],
                         ids=["spare gone", "current gone", "spare changed", "moved on", "swapped"])
def test_a_dropped_or_changed_key_needs_the_setting(feed, new):
    feed.release("2026.1.1.1", A, B)
    signer = A if A in new else B
    said = refuse(feed, "2026.1.1.2", *new, signer=signer, match=SETTING)
    for k in {A, B} ^ set(new):
        assert dp.fingerprint(k.raw) in said


def test_an_added_key_needs_the_setting(feed, monkeypatch):
    """Whoever holds an added key can sign for every app from then on."""
    feed.release("2026.1.1.1", A)
    refuse(feed, "2026.1.1.2", A, B, match=SETTING)
    monkeypatch.setenv(SETTING, f"add:{dp.fingerprint(B.raw)}")
    feed.release("2026.1.1.2", A, B)


def test_the_named_change_goes_through_and_only_that_one(feed, monkeypatch):
    feed.release("2026.1.1.1", A, B)
    a, c, d = (dp.fingerprint(k.raw) for k in (A, C, D))
    for wrong in ("1", "yes", "", f"drop:{a}", f"add:{c}", f"drop:{a},add:{d}",
                  f"drop:{c},add:{a}", f"drop:{a},add:{c},add:{d}", AB_TO_BC + ",junk"):
        monkeypatch.setenv(SETTING, wrong)
        refuse(feed, "2026.1.1.2", B, C, match=SETTING)
    monkeypatch.setenv(SETTING, f"  add:{c.upper()}  drop:{a} ")
    feed.release("2026.1.1.2", B, C)
    assert feed.at() == "2026.1.1.2"
    # left set by mistake, it allows no other change
    refuse(feed, "2026.1.1.3", C, D, match=SETTING)


def test_a_named_change_must_be_signed_by_a_key_the_apps_hold(feed, monkeypatch):
    feed.release("2026.1.1.1", A, B)
    monkeypatch.setenv(SETTING, AB_TO_BC)
    refuse(feed, "2026.1.1.2", B, C, signer=C, match=dp.fingerprint(B.raw))
    feed.release("2026.1.1.2", B, C, signer=B)


# ---------------------------------------------- the release tool: as today

@pytest.mark.parametrize("first, then", [((), ()), ((), (A, B)), ((A, B), (A, B)),
                                         ((A, B), (B, A))])
def test_no_key_a_first_key_and_the_same_keys_need_nothing(feed, first, then):
    feed.release("2026.1.1.1", *first)
    feed.release("2026.1.1.2", *then)
    assert feed.at() == "2026.1.1.2"


@pytest.mark.parametrize("signer", [A, B])
def test_the_very_first_release_and_either_signer(feed, signer):
    feed.release("2026.1.1.1", A, B, signer=signer)
    feed.release("2026.1.1.2", A, B, signer=signer)


# ---------------------------------------------- which release came last

def test_a_release_without_apps_does_not_hide_the_keys_before_it(feed):
    feed.release("2026.1.1.1", A, B)
    feed.release("2026.1.1.2", apps=False)
    refuse(feed, "2026.1.1.3", C, match="by hand")
    feed.release("2026.1.1.3", A, B)


def test_a_beta_is_compared_with_stable_too(feed):
    feed.release("2026.1.1.1", A, B)
    refuse(feed, "2026.1.1.2", C, channel="beta", match="stable")
    assert feed.at("beta") is None


def test_a_beta_is_compared_with_the_last_beta(feed):
    feed.release("2026.1.1.1", A, B, channel="beta")
    refuse(feed, "2026.1.1.2", C, channel="beta", match="beta")


def test_moving_back_is_compared_as_well(feed, monkeypatch):
    feed.release("2026.1.1.1", A, B)
    monkeypatch.setenv(SETTING, AB_TO_BC)
    feed.release("2026.1.1.2", B, C)
    with pytest.raises(nr.ReleaseError, match=SETTING):
        feed.publish("2026.1.1.1", allow_downgrade=True)


# ---------------------------------------------- the last release is unreadable

def _gone(f):
    (f.feed / "artifacts/neo-2026.1.1.1.tar.gz").unlink()
    (f.out / "neo-2026.1.1.1.tar.gz").unlink()


def _other_bytes(f):
    p = f.feed / "artifacts/neo-2026.1.1.1.tar.gz"
    p.write_bytes(p.read_bytes() + b"x")


def _cut_short(f):
    p = f.feed / "artifacts/neo-2026.1.1.1.tar.gz"
    p.write_bytes(p.read_bytes()[:200])


def _pointer(text):
    return lambda f: (f.feed / "v1/channels/stable.json").write_text(text)


BROKEN = {"package gone": _gone, "package changed": _other_bytes, "package cut short": _cut_short,
          "pointer junk": _pointer("{"), "pointer a list": _pointer("[]"),
          "pointer without version": _pointer("{}"),
          "version odd": _pointer('{"version": "../../x", "sha256": ""}'),
          "pointer gone": lambda f: (f.feed / "v1/channels/stable.json").unlink(),
          "pointer is a folder": lambda f: (
              (f.feed / "v1/channels/stable.json").unlink(),
              (f.feed / "v1/channels/stable.json").mkdir())}


@pytest.mark.parametrize("how", BROKEN)
@pytest.mark.parametrize("keys", [(A, B), ()], ids=["keyed", "no key"])
def test_an_unreadable_last_release_is_refused_plainly(feed, how, keys):
    feed.release("2026.1.1.1", A, B)
    BROKEN[how](feed)
    said = refuse(feed, "2026.1.1.2", *keys, match="last stable release")
    assert "cannot be read" in said and "Traceback" not in said


@pytest.mark.parametrize("listed", [b"{", b"[]", b'{"update_keys": "x"}', b'{"update_keys": []}',
                                    b'{"update_keys": ["AAAA"]}', b'{"update_keys": [1]}'])
def test_an_unreadable_last_app_list_is_refused(feed, monkeypatch, listed):
    with monkeypatch.context() as m:  # published by a tool that did not look
        m.setattr(nr.key_change, "check_package", lambda *a: None)
        feed.release("2026.1.1.1", listed=listed)
    refuse(feed, "2026.1.1.2", A, B, match="last stable release.*cannot be read")


def test_a_damaged_list_in_the_new_release_is_refused(feed):
    refuse(feed, "2026.1.1.1", listed=b"{", match="this release cannot be read")


def test_a_zstd_package_is_read_too(feed, monkeypatch):
    if not nr._have_zstd():
        pytest.skip("no zstd")
    import subprocess
    feed.make("2026.1.1.1", (A, B))
    gz = feed.out / "neo-2026.1.1.1.tar.gz"
    tar = subprocess.run(["gzip", "-dc", str(gz)], capture_output=True, check=True).stdout
    zst = feed.out / "neo-2026.1.1.1.tar.zst"
    subprocess.run(["zstd", "-q", "-o", str(zst)], input=tar, check=True)
    gz.unlink()
    signing.sign_file(feed.key, zst)
    feed.publish("2026.1.1.1")
    refuse(feed, "2026.1.1.2", C, match="by hand")
    feed.release("2026.1.1.2", A, B)


def test_a_beta_and_a_stable_change_can_be_named_together(feed, monkeypatch):
    """A beta pinned a wrong spare; the next beta puts it right."""
    a, b, c, d = (dp.fingerprint(k.raw) for k in (A, B, C, D))
    feed.release("2026.1.1.1", A, B)
    monkeypatch.setenv(SETTING, f"drop:{b},add:{c}")
    feed.release("2026.1.1.2", A, C, channel="beta")
    said = refuse(feed, "2026.1.1.3", A, D, channel="beta", match=SETTING)
    both = f"drop:{c},add:{d};drop:{b},add:{d}"
    assert both in said
    monkeypatch.setenv(SETTING, both)
    feed.release("2026.1.1.3", A, D, channel="beta")


def test_one_signature_must_do_for_beta_and_stable_apps(feed, monkeypatch):
    feed.release("2026.1.1.1", A, B)
    monkeypatch.setenv(SETTING, AB_TO_BC)
    feed.release("2026.1.1.2", B, C, channel="beta")
    refuse(feed, "2026.1.1.3", A, C, channel="beta", match="no single update key")


def test_a_lost_history_entry_is_not_guessed_over(feed):
    """The last release has no apps and the one before it is gone."""
    feed.release("2026.1.1.1", A, B)
    feed.release("2026.1.1.2", apps=False)
    _gone(feed)
    refuse(feed, "2026.1.1.3", A, B, match="cannot be read")


# ---------------------------------------------- the release job

@pytest.fixture()
def last(keyed, tmp_path, pubkey, monkeypatch):
    """The box of the release job, with a public release on its feed."""
    (tmp_path / "rel").mkdir()
    f = Feed(tmp_path / "rel", pubkey)
    monkeypatch.setenv("NEO_FEED_DIR", str(f.feed))
    return f


def test_the_job_stops_before_it_builds_or_asks_for_a_signature(last, keyed, cut, monkeypatch):
    last.release("2026.1.1.1", C, D)
    monkeypatch.setattr(rj, "build_desktop", lambda *a, **k: pytest.fail("built anyway"))
    j = cut(keyed)
    assert j["state"] == "refused" and "by hand" in j["error"] and cut.steps == [], j


def test_the_job_names_the_change_then_takes_it(last, keyed, cut, tmp_path, monkeypatch):
    last.release("2026.1.1.1", B, C)
    j = cut(keyed)
    assert j["state"] == "refused" and SETTING in j["error"] and "waiting" not in str(j), j
    want = f"drop:{dp.fingerprint(C.raw)},add:{dp.fingerprint(A.raw)}"
    assert want in j["error"]
    monkeypatch.setenv(SETTING, want)
    j = cut(keyed)
    assert "waits for its signature" in j["error"], j
    # told before signing which key will do
    assert dp.fingerprint(B.raw) in j["error"] and dp.fingerprint(A.raw) not in j["error"]
    jobs.attach(j["desktop"]["waiting"]["build"], A, tmp_path)
    j = cut(keyed)
    assert j["state"] == "failed" and dp.fingerprint(B.raw) in j["error"] and cut.steps == [], j
    jobs.attach(j["desktop"]["key"] and "desktop-cache/" + j["desktop"]["key"], B, tmp_path)
    assert cut(keyed)["state"] == "done"


def test_the_job_refuses_when_the_last_release_is_unreadable(last, keyed, cut):
    last.release("2026.1.1.1", A, B)
    _gone(last)
    j = cut(keyed)
    assert j["state"] == "refused" and "cannot be read" in j["error"] and cut.steps == [], j


def test_the_job_refuses_apps_without_a_key_after_keyed_ones(last, box, cut):
    for n in ("update_pubkey.pem", "update_pubkey_spare.pem"):
        (box.repo / "desktop" / n).unlink()
    jobs.pin(box)
    last.release("2026.1.1.1", A, B)
    j = cut(box)
    assert j["state"] == "refused" and "by hand" in j["error"] and cut.steps == [], j


def test_the_job_without_a_change_waits_as_before(last, keyed, cut):
    last.release("2026.1.1.1", A, B)
    j = cut(keyed)
    assert "waits for its signature" in j["error"] and j["desktop"]["waiting"], j


def test_a_job_that_builds_no_apps_is_not_asked(last, keyed, cut, monkeypatch):
    last.release("2026.1.1.1", C)
    monkeypatch.setenv("NEO_RELEASE_DESKTOP", "off")
    assert cut(keyed)["state"] == "done"


def test_the_setting_reaches_a_background_job():
    assert SETTING in rj.JOB_ENV


# ------------------------------------------------ what a hostile review found

def test_a_last_release_from_before_the_rename_is_read(feed):
    """Its list sits under vulcan/. Not finding it refused every next release."""
    feed.release("2026.1.1.1", root="vulcan")
    feed.release("2026.1.1.2", A, B)
    assert feed.at() == "2026.1.1.2"


def test_keys_under_the_old_folder_name_still_count(feed):
    feed.release("2026.1.1.1", A, B, root="vulcan")
    refuse(feed, "2026.1.1.2", C, match="by hand")


def test_an_empty_key_entry_is_not_read_as_no_key(feed, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(nr.key_change, "check_package", lambda *a: None)
        feed.release("2026.1.1.1", listed=b'{"version": "0.9.0", "files": {}, "update_keys": null}')
    refuse(feed, "2026.1.1.2", A, match="damaged")


def test_a_missing_unpacker_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(nr.key_change.shutil, "which", lambda n: None)
    with pytest.raises(nr.key_change._Unreadable, match="zstd.*not installed"):
        nr.key_change.app_list(tmp_path / "neo-1.tar.zst", "1")


def test_the_printed_setting_survives_a_shell(feed, monkeypatch):
    """Two changes are joined with ';', which a shell would cut in half."""
    import re
    import subprocess
    feed.release("2026.1.1.1", A, B)
    monkeypatch.setenv(SETTING, AB_TO_BC)
    feed.release("2026.1.1.2", B, C, signer=B, channel="beta")
    monkeypatch.delenv(SETTING)
    said = refuse(feed, "2026.1.1.3", B, D, signer=B, channel="beta", match=SETTING)
    line = re.search(rf"{SETTING}='[^']*'", said).group(0)
    assert ";" in line
    got = subprocess.run(["sh", "-c", f'{line}; printf %s "${SETTING}"'],
                         capture_output=True, text=True).stdout
    monkeypatch.setenv(SETTING, got)
    feed.publish("2026.1.1.3", "beta")
