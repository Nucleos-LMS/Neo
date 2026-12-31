"""neo/domain/app_image.py — a service app's own userspace, network-free.

Every test here runs against an in-memory mirror (a dict of url -> bytes) so
the whole pipeline — signed base SHA256SUMS, signed InRelease, Packages
index, dependency resolution, .deb unpack, cache, prune — is exercised
without touching the internet. The signature checks are covered twice: a
fake signer for the pipeline, and the REAL gpgv against a throwaway key for
the refusal paths (BADSIG / NO_PUBKEY / garbage)."""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from neo.domain import app_image as ai  # noqa: E402

MIRROR = "http://mirror.test/ubuntu"
CDIMAGE = "https://cdimage.test/ubuntu-base/releases"
SPEC = {"distro": "ubuntu", "suite": "noble", "packages": ["app"]}


# ---------------------------------------------------------- builders --

def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _tar(entries, *, gz: bool = False) -> bytes:
    """entries: (name, kind, payload, mode). kind in file/dir/sym/lnk/chr."""
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        for name, kind, payload, mode in entries:
            ti = tarfile.TarInfo(name)
            ti.mode = mode
            if kind == "file":
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
                continue
            ti.type = {"dir": tarfile.DIRTYPE, "sym": tarfile.SYMTYPE,
                       "lnk": tarfile.LNKTYPE, "chr": tarfile.CHRTYPE}[kind]
            if kind in ("sym", "lnk"):
                ti.linkname = payload
            tf.addfile(ti)
    # mtime=0: byte-identical across runs, so image ids are reproducible
    return gzip.compress(bio.getvalue(), mtime=0) if gz else bio.getvalue()


def _ar(members: list[tuple[str, bytes]]) -> bytes:
    out = b"!<arch>\n"
    for name, data in members:
        hdr = (f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n").encode()
        assert len(hdr) == 60
        out += hdr + data + (b"\n" if len(data) & 1 else b"")
    return out


def _deb(entries) -> bytes:
    return _ar([("debian-binary", b"2.0\n"),
                ("control.tar.gz", _tar([], gz=True)),
                ("data.tar.gz", _tar(entries, gz=True))])


def _stanza(name, version, deb, url_path, **fields) -> str:
    lines = [f"Package: {name}", "Architecture: amd64", f"Version: {version}",
             f"Filename: {url_path}", f"Size: {len(deb)}", f"SHA256: {_sha(deb)}"]
    lines += [f"{k.replace('_', '-')}: {v}" for k, v in fields.items()]
    return "\n".join(lines) + "\n"


class FakeTrust:
    """InRelease is 'signed' by a prefix; SHA256SUMS by sha256(data)."""
    keyring = "fake-keyring"
    PREFIX = b"-----FAKE SIGNED-----\n"

    def clearsigned(self, data: bytes) -> bytes:
        if not data.startswith(self.PREFIX):
            raise ai.VerificationError("fake gpgv: BADSIG")
        return data[len(self.PREFIX):]

    def detached(self, data: bytes, sig: bytes) -> None:
        if sig != b"sig:" + _sha(data).encode():
            raise ai.VerificationError("fake gpgv: BADSIG on SHA256SUMS")


def _inrelease(dist: str, files: dict[str, bytes]) -> bytes:
    body = f"Origin: Ubuntu\nSuite: {dist}\nCodename: noble\nSHA256:\n"
    body += "".join(f" {_sha(b)} {len(b)} {rel}\n" for rel, b in files.items())
    return FakeTrust.PREFIX + body.encode()


class World:
    """A complete fake Ubuntu: cdimage base + three signed pockets."""

    def __init__(self, extra_debs: dict | None = None, extra_stanzas: str = ""):
        self.files: dict[str, bytes] = {}
        self.fetched: list[str] = []
        status = ("Package: libc6\nStatus: install ok installed\nVersion: 2.39\n\n"
                  "Package: base-files\nStatus: install ok installed\nVersion: 13\n"
                  "Provides: base\n")
        self.base = _tar([
            ("./bin", "dir", None, 0o755),
            ("./bin/sh", "file", b"#!fake-sh\n", 0o755),
            ("./etc", "dir", None, 0o755),
            ("./etc/resolv.conf", "sym", "../run/systemd/resolve/stub-resolv.conf", 0o777),
            ("./tmp", "dir", None, 0o755),
            ("./var/lib/dpkg/status", "file", status.encode(), 0o644),
        ], gz=True)
        rel = f"{CDIMAGE}/24.04/release"
        sums = (f"{_sha(self.base)} *ubuntu-base-24.04.5-base-amd64.tar.gz\n"
                f"{'1' * 64} *ubuntu-base-24.04.1-base-amd64.tar.gz\n"
                f"{'2' * 64} *ubuntu-base-24.04.9-base-arm64.tar.gz\n").encode()
        self.files[f"{rel}/SHA256SUMS"] = sums
        self.files[f"{rel}/SHA256SUMS.gpg"] = b"sig:" + _sha(sums).encode()
        self.files[f"{rel}/ubuntu-base-24.04.5-base-amd64.tar.gz"] = self.base

        debs = {
            "app_1.0": _deb([("./usr/bin/app", "file", b"APP", 0o4755),
                             ("./usr/share/doc/app/copyright", "file", b"(c)", 0o644)]),
            "libfoo_1.0": _deb([("./usr/lib/libfoo.so.1", "file", b"OLD", 0o644)]),
            "libfoo_1.1": _deb([("./usr/lib/libfoo.so.1", "file", b"NEW", 0o644),
                                ("./usr/lib/libfoo.so", "sym", "/usr/lib/libfoo.so.1", 0o777)]),
            "libalt_1.0": _deb([("./usr/lib/libalt.so", "file", b"ALT", 0o644)]),
            "postfix_3.0": _deb([("./usr/sbin/postfix", "file", b"MTA", 0o755)]),
        }
        debs.update(extra_debs or {})
        self.debs = debs

        def pool(key):
            return f"pool/main/{key[0]}/{key}_amd64.deb"

        for key, b in debs.items():
            self.files[f"{MIRROR}/{pool(key)}"] = b
        release = (
            _stanza("app", "1.0", debs["app_1.0"], pool("app_1.0"),
                    Depends="libfoo (>= 1.0) | libalt, mail-transport-agent, libc6 (>= 2.34)")
            + "\n" + _stanza("libfoo", "1.0", debs["libfoo_1.0"], pool("libfoo_1.0"))
            + "\n" + _stanza("libalt", "1.0", debs["libalt_1.0"], pool("libalt_1.0"))
            + "\n" + _stanza("postfix", "3.0", debs["postfix_3.0"], pool("postfix_3.0"),
                             Provides="mail-transport-agent")
            + extra_stanzas)
        updates = _stanza("libfoo", "1.1", debs["libfoo_1.1"], pool("libfoo_1.1"))
        for dist, main in (("noble", release), ("noble-updates", updates),
                           ("noble-security", "")):
            idx = {}
            for comp, text in (("main", main), ("universe", "")):
                rel_path = f"{comp}/binary-amd64/Packages.gz"
                blob = gzip.compress(text.encode(), mtime=0)
                idx[rel_path] = blob
                self.files[f"{MIRROR}/dists/{dist}/{rel_path}"] = blob
            self.files[f"{MIRROR}/dists/{dist}/InRelease"] = _inrelease(dist, idx)

    def fetch(self, url: str, dest: Path, max_bytes: int) -> None:
        self.fetched.append(url)
        if url not in self.files:
            raise ai.ImageError(f"404 {url}")
        b = self.files[url]
        if len(b) > max_bytes:
            raise ai.ImageError("too big")
        Path(dest).write_bytes(b)

    def ensure(self, tmp: Path, spec=SPEC, **kw):
        return ai.ensure_image(tmp / "images", spec, cache_dir=tmp / "cache",
                               fetch=self.fetch, trust=FakeTrust(), mirror=MIRROR,
                               cdimage=CDIMAGE, **kw)


def _nothing_outside(tmp: Path, allowed: set[str]) -> None:
    assert {p.name for p in tmp.iterdir()} <= allowed, sorted(p.name for p in tmp.iterdir())


# ---------------------------------------------------------- versions --

@pytest.mark.parametrize("a,b,sign", [
    ("1.0", "1.0", 0),
    ("1.10", "1.9", 1),
    ("1.0~rc1", "1.0", -1),
    ("1:0.1", "2.0", 1),
    ("1.0-1ubuntu1", "1.0-1", 1),
    ("9.12-1ubuntu1.24.04.1", "9.12-1ubuntu1", 1),
    ("2.39-0ubuntu8.3", "2.39-0ubuntu8.10", -1),
    ("1.0+dfsg", "1.0", 1),
])
def test_version_cmp_matches_dpkg(a, b, sign):
    got = ai.version_cmp(a, b)
    assert (got > 0) - (got < 0) == sign
    back = ai.version_cmp(b, a)
    assert (back > 0) - (back < 0) == -sign


def test_dpkg_agrees_where_available():
    """Cross-check the port against the real dpkg on hosts that have it."""
    if not shutil.which("dpkg"):
        pytest.skip("no dpkg")
    for a, b in [("1.0~rc1", "1.0"), ("1:0.1", "2.0"), ("1.0-1ubuntu1", "1.0-1"),
                 ("2.39-0ubuntu8.3", "2.39-0ubuntu8.10"), ("1.0+dfsg", "1.0")]:
        lt = subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0
        assert lt == (ai.version_cmp(a, b) < 0), (a, b)


# -------------------------------------------------------------- spec --

def test_normalize_sorts_and_dedups():
    n = ai.normalize({"distro": "ubuntu", "suite": "noble",
                      "packages": ["jq", "curl", "jq"]})
    assert n == {"distro": "ubuntu", "suite": "noble", "packages": ["curl", "jq"]}


@pytest.mark.parametrize("bad", [
    None,
    {"distro": "debian", "suite": "noble", "packages": ["a"]},
    {"distro": "ubuntu", "suite": "jammy", "packages": ["a"]},
    {"distro": "ubuntu", "suite": "noble", "packages": []},
    {"distro": "ubuntu", "suite": "noble", "packages": [f"p{i}" for i in range(41)]},
    {"distro": "ubuntu", "suite": "noble", "packages": ["../etc"]},
    {"distro": "ubuntu", "suite": "noble", "packages": ["Curl"]},
    {"distro": "ubuntu", "suite": "noble", "packages": ["a"], "mirror": "http://evil"},
])
def test_normalize_refuses(bad):
    with pytest.raises(ai.ImageError):
        ai.normalize(bad)


def test_parse_relations():
    assert ai.parse_relations("a (>= 1) | b:any, c, d [amd64]") == [["a", "b"], ["c"], ["d"]]
    assert ai.parse_relations(None) == []


# --------------------------------------------------------- resolution --

def _index(text: str, pocket="noble") -> ai.Index:
    idx = ai.Index()
    idx.add_stanzas(ai.iter_stanzas(text.splitlines()), pocket=pocket)
    return idx


def _st(name, version="1", **f):
    extra = "".join(f"{k.replace('_', '-')}: {v}\n" for k, v in f.items())
    return (f"Package: {name}\nArchitecture: amd64\nVersion: {version}\n"
            f"Filename: pool/{name}.deb\nSize: 1\nSHA256: {'a' * 64}\n{extra}\n")


def test_resolve_on_a_fake_index():
    idx = _index(_st("app", Depends="libbar | libbase, mta, libc6", Pre_Depends="init-sys")
                 + _st("libbar") + _st("libbase") + _st("exim", Provides="mta")
                 + _st("init-sys") + _st("unused"))
    got = [p.name for p in ai.resolve(["app"], idx, installed={"libc6", "libbase"})]
    # an alternative the base already satisfies wins over the first one listed
    assert "libbar" not in got
    assert sorted(got) == ["app", "exim", "init-sys"]
    assert got[0] == "app"


def test_resolve_takes_the_first_available_alternative_and_a_provider():
    idx = _index(_st("app", Depends="ghost | second, virt") + _st("second")
                 + _st("zz-prov", Provides="virt") + _st("aa-prov", Provides="virt"))
    got = sorted(p.name for p in ai.resolve(["app"], idx, installed=set()))
    assert got == ["aa-prov", "app", "second"]


def test_resolve_newest_version_across_pockets():
    idx = _index(_st("lib", "1.0"), pocket="noble")
    idx.add_stanzas(ai.iter_stanzas(_st("lib", "1.0-1ubuntu0.1").splitlines()), pocket="noble-security")
    idx.add_stanzas(ai.iter_stanzas(_st("lib", "0.9").splitlines()), pocket="noble-updates")
    (p,) = ai.resolve(["lib"], idx, installed=set())
    assert (p.version, p.pocket) == ("1.0-1ubuntu0.1", "noble-security")


def test_resolve_names_what_is_missing():
    idx = _index(_st("app", Depends="nowhere"))
    with pytest.raises(ai.ImageError, match="nowhere"):
        ai.resolve(["app"], idx, installed=set())
    with pytest.raises(ai.ImageError, match="not-a-package"):
        ai.resolve(["not-a-package"], idx, installed=set())


def test_requested_package_already_in_the_base_is_not_reinstalled():
    idx = _index(_st("libc6"))
    assert ai.resolve(["libc6"], idx, installed={"libc6"}) == []


# ------------------------------------------------------- full pipeline --

def test_builds_an_image_from_a_fake_mirror(tmp_path):
    w = World()
    res = w.ensure(tmp_path)
    assert res["reused"] is False
    root = Path(res["rootfs"])
    mf = res["manifest"]
    assert [p["name"] for p in mf["packages"]][0] == "app"
    assert sorted(p["name"] for p in mf["packages"]) == ["app", "libfoo", "postfix"]
    assert {p["name"]: p["version"] for p in mf["packages"]}["libfoo"] == "1.1"
    assert mf["base"]["name"] == "ubuntu-base-24.04.5-base-amd64.tar.gz"   # newest amd64
    assert mf["package_count"] == 3 and mf["rootfs_bytes"] > 0
    assert mf["keyring"] == "fake-keyring"
    assert res["id"] == mf["id"] and Path(res["rootfs"]).parent.name == res["id"]

    assert (root / "usr/lib/libfoo.so.1").read_bytes() == b"NEW"        # the update won
    assert os.readlink(root / "usr/lib/libfoo.so") == "/usr/lib/libfoo.so.1"
    assert not (root / "usr/lib/libalt.so").exists()
    app = root / "usr/bin/app"
    assert app.read_bytes() == b"APP"
    assert not (app.stat().st_mode & (stat.S_ISUID | stat.S_ISGID)), "setuid must be stripped"
    # mountpoints the unit binds onto, and resolv.conf no longer a dangling link
    for d in ai.MOUNT_DIRS:
        assert (root / d).is_dir(), d
    for f in ai.MOUNT_FILES:
        assert (root / f).is_file() and not (root / f).is_symlink(), f
    assert stat.S_IMODE((root / "tmp").stat().st_mode) == 0o1777
    assert mf["ca_bundle_certs"] == 0
    assert not list((tmp_path / "images").glob(".build-*"))


def test_image_id_is_content_addressed(tmp_path):
    a = World().ensure(tmp_path / "a")
    b = World().ensure(tmp_path / "b")
    assert a["id"] == b["id"]
    c = World().ensure(tmp_path / "c", spec={**SPEC, "packages": ["app", "libalt"]})
    assert c["id"] != a["id"]


def test_cache_reuse_touches_no_network(tmp_path):
    w = World()
    first = w.ensure(tmp_path)

    def offline(url, dest, max_bytes):
        raise AssertionError(f"reuse must not fetch {url}")

    again = ai.ensure_image(tmp_path / "images", {**SPEC, "packages": ["app", "app"]},
                            cache_dir=tmp_path / "cache", fetch=offline, trust=FakeTrust(),
                            mirror=MIRROR, cdimage=CDIMAGE)
    assert again["reused"] is True and again["id"] == first["id"]
    assert again["rootfs"] == first["rootfs"]


def test_stale_image_re_resolves_but_reuses_identical_content(tmp_path):
    w = World()
    first = w.ensure(tmp_path, now=1_000_000.0)
    w.fetched.clear()
    later = 1_000_000.0 + ai.MAX_AGE_S + 1
    res = w.ensure(tmp_path, now=later)
    assert res["reused"] is True and res["id"] == first["id"]
    assert res["manifest"]["built_at"] == later                   # age re-armed
    assert not [u for u in w.fetched if u.endswith(".deb")], "debs come from the blob cache"
    assert not [u for u in w.fetched if u.endswith(".tar.gz")]


def test_refresh_picks_up_a_new_security_update(tmp_path):
    w = World()
    first = w.ensure(tmp_path)
    newer = _deb([("./usr/lib/libfoo.so.1", "file", b"SEC", 0o644)])
    path = "pool/main/l/libfoo_1.1-0ubuntu0.1_amd64.deb"
    w.files[f"{MIRROR}/{path}"] = newer
    sec = _stanza("libfoo", "1.1-0ubuntu0.1", newer, path)
    blob = gzip.compress(sec.encode(), mtime=0)
    w.files[f"{MIRROR}/dists/noble-security/main/binary-amd64/Packages.gz"] = blob
    w.files[f"{MIRROR}/dists/noble-security/InRelease"] = _inrelease(
        "noble-security", {"main/binary-amd64/Packages.gz": blob,
                           "universe/binary-amd64/Packages.gz": gzip.compress(b"", mtime=0)})
    assert w.ensure(tmp_path)["id"] == first["id"]              # cached, no refresh
    res = w.ensure(tmp_path, refresh=True)
    assert res["reused"] is False and res["id"] != first["id"]
    assert (Path(res["rootfs"]) / "usr/lib/libfoo.so.1").read_bytes() == b"SEC"
    # the previous image is kept as the one rollback
    assert Path(first["rootfs"]).is_dir()


def test_prune_keeps_two_images(tmp_path):
    ids = []
    for i, extra in enumerate([[], ["libalt"], ["postfix"]]):
        res = World().ensure(tmp_path, spec={**SPEC, "packages": ["app", *extra]},
                             now=1_000_000.0 + i)
        ids.append(res["id"])
    assert len(set(ids)) == 3
    left = sorted(p.name for p in (tmp_path / "images").iterdir() if not p.name.startswith("."))
    assert left == sorted(ids[1:]), "newest two survive, oldest pruned"


# ---------------------------------------------------- refusal paths --

def test_bad_inrelease_signature_refuses_and_builds_nothing(tmp_path):
    w = World()
    url = f"{MIRROR}/dists/noble-updates/InRelease"
    w.files[url] = w.files[url][len(FakeTrust.PREFIX):]          # signature stripped
    with pytest.raises(ai.VerificationError):
        w.ensure(tmp_path)
    assert not [p for p in (tmp_path / "images").iterdir() if p.name != ".lock"]


def test_bad_base_signature_refuses(tmp_path):
    w = World()
    w.files[f"{CDIMAGE}/24.04/release/SHA256SUMS.gpg"] = b"sig:" + b"0" * 64
    with pytest.raises(ai.VerificationError):
        w.ensure(tmp_path)
    assert not [u for u in w.fetched if u.endswith(".tar.gz")], "base never downloaded"


def test_replayed_inrelease_for_another_suite_refuses(tmp_path):
    w = World()
    w.files[f"{MIRROR}/dists/noble-security/InRelease"] = w.files[
        f"{MIRROR}/dists/noble/InRelease"]
    with pytest.raises(ai.VerificationError, match="Suite"):
        w.ensure(tmp_path)


def test_sha_mismatch_on_a_deb_refuses(tmp_path):
    w = World()
    url = f"{MIRROR}/pool/main/p/postfix_3.0_amd64.deb"
    w.files[url] = w.files[url][:-1] + b"X"                     # same size, wrong bytes
    with pytest.raises(ai.VerificationError, match="sha256 mismatch"):
        w.ensure(tmp_path)
    assert not [p for p in (tmp_path / "images").iterdir() if p.name != ".lock"]
    assert _sha(w.files[url]) not in {p.name for p in (tmp_path / "cache").iterdir()}
    assert not list((tmp_path / "cache").glob(".dl-*"))


def test_sha_mismatch_on_a_packages_index_refuses(tmp_path):
    w = World()
    url = f"{MIRROR}/dists/noble/main/binary-amd64/Packages.gz"
    w.files[url] = gzip.compress(b"Package: evil\n", mtime=0)
    with pytest.raises(ai.VerificationError):
        w.ensure(tmp_path)


def test_a_cached_blob_that_rotted_is_refetched(tmp_path):
    w = World()
    w.ensure(tmp_path)
    blob = tmp_path / "cache" / _sha(w.debs["postfix_3.0"])
    blob.write_bytes(b"rotten")
    shutil.rmtree(tmp_path / "images")
    w.ensure(tmp_path)
    assert blob.read_bytes() == w.debs["postfix_3.0"]


@pytest.mark.parametrize("entries,why", [
    ([("../escape", "file", b"x", 0o644)], "climbs"),
    ([("./a/../../escape", "file", b"x", 0o644)], "climbs"),
    ([("/etc/escape", "file", b"x", 0o644)], "absolute"),
    ([("./evil", "sym", "../../..", 0o777)], "escapes"),
    ([("./usr", "dir", None, 0o755), ("./usr/evil", "sym", "../..", 0o777)], "escapes"),
    ([("./h", "lnk", "../../etc/passwd", 0o644)], "climbs"),
])
def test_safe_extract_refuses_traversal(tmp_path, entries, why):
    root = tmp_path / "root"
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(_tar(entries))) as tf:
        with pytest.raises(ai.UnsafeArchive, match=why):
            ai.safe_extract(tf, root)
    _nothing_outside(tmp_path, {"root"})


def test_absolute_symlink_is_rerooted_not_followed_to_the_host(tmp_path):
    """`etc -> /` then `etc/owned`: a naive extractor writes /owned on the
    HOST. Chroot semantics put it at <root>/owned."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    entries = [("./etc", "sym", "/", 0o777),
               ("./etc/owned", "file", b"in", 0o644),
               ("./sneak", "sym", str(outside), 0o777),
               ("./sneak/x", "file", b"in", 0o644)]
    with tarfile.open(fileobj=io.BytesIO(_tar(entries))) as tf:
        ai.safe_extract(tf, root)
    assert (root / "owned").read_bytes() == b"in"
    assert not list(outside.iterdir()), "nothing written through to the host path"
    assert (root / outside.relative_to("/") / "x").read_bytes() == b"in"
    _nothing_outside(tmp_path, {"root", "outside"})


def test_write_through_a_relative_link_stays_inside(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    entries = [("./usr/lib", "dir", None, 0o755),
               ("./lib", "sym", "usr/lib", 0o777),
               ("./lib/libx.so", "file", b"x", 0o644),
               ("./usr/lib/up", "sym", "../..", 0o777),        # = root, allowed
               ("./usr/lib/up/top", "file", b"t", 0o644)]
    with tarfile.open(fileobj=io.BytesIO(_tar(entries))) as tf:
        ai.safe_extract(tf, root)
    assert (root / "usr/lib/libx.so").read_bytes() == b"x"
    assert (root / "top").read_bytes() == b"t"
    _nothing_outside(tmp_path, {"root"})


def test_hardlink_must_point_at_a_file_in_the_image(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    ok = [("./a", "file", b"A", 0o644), ("./b", "lnk", "./a", 0o644)]
    with tarfile.open(fileobj=io.BytesIO(_tar(ok))) as tf:
        ai.safe_extract(tf, root)
    assert os.path.samefile(root / "a", root / "b")
    bad = [("./l", "sym", "/etc", 0o777), ("./c", "lnk", "./l", 0o644)]
    with tarfile.open(fileobj=io.BytesIO(_tar(bad))) as tf:
        with pytest.raises(ai.UnsafeArchive, match="hardlink"):
            ai.safe_extract(tf, root)


def test_device_nodes_are_skipped(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(_tar([("./dev/sda", "chr", None, 0o666)]))) as tf:
        ai.safe_extract(tf, root)
    assert not (root / "dev/sda").exists()


def test_a_malicious_deb_aborts_the_build_and_leaves_nothing(tmp_path):
    evil = _deb([("./usr/lib/x", "sym", "../../../..", 0o777)])
    w = World(extra_debs={"evil_1": evil},
              extra_stanzas="\n" + _stanza("evil", "1", evil, "pool/main/e/evil_1_amd64.deb"))
    with pytest.raises(ai.UnsafeArchive):
        w.ensure(tmp_path, spec={**SPEC, "packages": ["app", "evil"]})
    assert not [p for p in (tmp_path / "images").iterdir() if p.name != ".lock"]


def test_ca_bundle_is_assembled_when_ca_certificates_is_present(tmp_path):
    pem = b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    ca = _deb([("./usr/share/ca-certificates/mozilla/A.crt", "file", pem, 0o644),
               ("./usr/share/ca-certificates/mozilla/B.crt", "file", pem, 0o644),
               ("./etc/ssl/certs", "dir", None, 0o755)])
    w = World(extra_debs={"ca-certificates_1": ca},
              extra_stanzas="\n" + _stanza("ca-certificates", "1", ca,
                                           "pool/main/c/ca-certificates_1_amd64.deb"))
    res = w.ensure(tmp_path, spec={**SPEC, "packages": ["app", "ca-certificates"]})
    assert res["manifest"]["ca_bundle_certs"] == 2
    assert (Path(res["rootfs"]) / "etc/ssl/certs/ca-certificates.crt").read_bytes() == pem * 2


def test_an_image_without_a_shell_is_refused(tmp_path):
    w = World()
    base = _tar([("./var/lib/dpkg/status", "file",
                  b"Package: libc6\nStatus: install ok installed\n", 0o644)], gz=True)
    rel = f"{CDIMAGE}/24.04/release"
    w.files[f"{rel}/ubuntu-base-24.04.5-base-amd64.tar.gz"] = base
    sums = f"{_sha(base)} *ubuntu-base-24.04.5-base-amd64.tar.gz\n".encode()
    w.files[f"{rel}/SHA256SUMS"] = sums
    w.files[f"{rel}/SHA256SUMS.gpg"] = b"sig:" + _sha(sums).encode()
    with pytest.raises(ai.ImageError, match="/bin/sh"):
        w.ensure(tmp_path)


# ------------------------------------------------ the REAL gpgv path --

@pytest.fixture(scope="module")
def gpg_key():
    """A throwaway signing key in a short /tmp homedir (gpg-agent's socket
    path must stay under ~100 bytes). Skipped where gpg is unavailable."""
    if not (shutil.which("gpg") and shutil.which("gpgv")):
        pytest.skip("gpg/gpgv not installed")
    home = tempfile.mkdtemp(prefix="eg", dir="/tmp")
    env = {**os.environ, "GNUPGHOME": home}
    try:
        r = subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                            "--quick-gen-key", "echo-test <t@example.invalid>", "ed25519",
                            "sign", "never"], env=env, capture_output=True, timeout=60)
        if r.returncode != 0:
            pytest.skip(f"cannot generate a gpg key here: {r.stderr[:200]!r}")
        kr = Path(home) / "pub.gpg"
        subprocess.run(["gpg", "--batch", "--export", "-o", str(kr)], env=env, check=True,
                       capture_output=True, timeout=30)

        def sign(data: bytes, *, clear: bool) -> bytes:
            mode = "--clearsign" if clear else "--detach-sign"
            return subprocess.run(["gpg", "--batch", "--pinentry-mode", "loopback",
                                   "--passphrase", "", mode, "-o", "-"], input=data, env=env,
                                  capture_output=True, check=True, timeout=30).stdout
        yield {"keyring": str(kr), "sign": sign}
    finally:
        subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=env, capture_output=True)
        shutil.rmtree(home, ignore_errors=True)


def test_real_gpgv_accepts_a_good_signature(gpg_key):
    signed = gpg_key["sign"](b"Suite: noble\n", clear=True)
    assert b"Suite: noble" in ai.Gpgv(gpg_key["keyring"]).clearsigned(signed)
    data = b"abc  file\n"
    ai.Gpgv(gpg_key["keyring"]).detached(data, gpg_key["sign"](data, clear=False))


def test_real_gpgv_refuses_a_tampered_clearsigned_file(gpg_key):
    signed = gpg_key["sign"](b"Suite: noble\nSHA256:\n aaaa 1 main\n", clear=True)
    tampered = signed.replace(b"aaaa", b"bbbb")
    with pytest.raises(ai.VerificationError, match="BADSIG"):
        ai.Gpgv(gpg_key["keyring"]).clearsigned(tampered)


def test_real_gpgv_refuses_a_tampered_detached_payload(gpg_key):
    sig = gpg_key["sign"](b"good\n", clear=False)
    with pytest.raises(ai.VerificationError, match="BADSIG"):
        ai.Gpgv(gpg_key["keyring"]).detached(b"evil\n", sig)


def test_real_gpgv_refuses_a_key_not_in_the_keyring(gpg_key, tmp_path):
    """Signed by a valid key — just not one the pinned keyring trusts."""
    other = ai.KEYRING if Path(ai.KEYRING).is_file() else None
    if other is None:
        empty = tmp_path / "empty.gpg"
        empty.write_bytes(b"")
        other = str(empty)
    signed = gpg_key["sign"](b"Suite: noble\n", clear=True)
    with pytest.raises(ai.VerificationError):
        ai.Gpgv(other).clearsigned(signed)


def test_real_gpgv_refuses_garbage_and_a_missing_keyring(tmp_path):
    if not shutil.which("gpgv"):
        pytest.skip("gpgv not installed")
    kr = ai.KEYRING if Path(ai.KEYRING).is_file() else str(tmp_path / "none.gpg")
    with pytest.raises(ai.VerificationError):
        ai.Gpgv(kr).clearsigned(b"Suite: noble\nnot signed at all\n")
    with pytest.raises(ai.VerificationError, match="missing"):
        ai.Gpgv(str(tmp_path / "no-such.gpg")).clearsigned(b"x")
