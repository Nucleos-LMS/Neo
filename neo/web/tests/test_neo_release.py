"""Neo release pipeline: signing, leak gate, build -> verify -> publish.

Every test builds a THROWAWAY git repo in tmp and runs the real CLI functions
against it with --spa skip, so nothing here touches the deployed tree, the
network, or a database.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import signing  # noqa: E402
import neo_leakcheck as lc  # noqa: E402
import neo_release as nr  # noqa: E402

# The publisher's domain and credential directory come from its roster at
# scan time (the tool itself carries none); these are neutral stand-ins.
ORG = "org-example.test"
CREDS = "/srv/org-example/credentials"
ROSTER_TEXT = f"domain: {ORG}\npath: {CREDS}\n"
# Person names come from the roster too; these tests hand it one first name.
NAMES = lc.Roster.from_text("person_first: Alex\n" + ROSTER_TEXT)


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


def _mkrepo(tmp: Path, files: dict[str, str]) -> Path:
    repo = tmp / "src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


CLEAN = {
    "app/main.py": "print('hello')\n",
    "requirements.txt": "requests\n",
    ".env": "SECRET=1\n",
    "app/.env.example": "X=\n",
    "data/state.db": "x",
    "app/tests/test_x.py": f"EMAIL='a@{ORG}'\n",
    "skills/users/a.md": f"a@{ORG}\n",
    "README.md": "neutral docs\n",
}


@pytest.fixture(autouse=True)
def _leak_roster(tmp_path, monkeypatch):
    """build() refuses without a leak roster (W5, at X's ask): give every
    build here a fixture roster."""
    (tmp_path / "roster.txt").write_text("person: Alex Example\n" + ROSTER_TEXT)
    monkeypatch.setenv("NEO_LEAK_ROSTER", str(tmp_path / "roster.txt"))


@pytest.fixture()
def keys(tmp_path):
    return signing.generate_keypair(tmp_path / "keys")


# ---------------------------------------------------------------- signing

def test_keygen_mode_and_no_overwrite(tmp_path):
    info = signing.generate_keypair(tmp_path / "k")
    assert oct(os.stat(info["private_key"]).st_mode & 0o777) == "0o600"
    assert info["fingerprint"].startswith("ed25519:")
    assert "PRIVATE" not in json.dumps(info)
    with pytest.raises(signing.SigningError):
        signing.generate_keypair(tmp_path / "k")


def test_group_readable_key_refused(keys):
    os.chmod(keys["private_key"], 0o640)
    with pytest.raises(signing.SigningError):
        signing.load_private_key(keys["private_key"])


def test_sign_verify_and_tamper(tmp_path, keys):
    f = tmp_path / "blob"
    f.write_bytes(b"abc" * 1000)
    k = signing.load_private_key(keys["private_key"])
    signing.sign_file(k, f)
    pub = signing.load_public_key(keys["public_key"])
    assert signing.verify_file(pub, f)
    # signature is over the RAW sha256 digest (the shared contract)
    sig = base64.b64decode((tmp_path / "blob.sig").read_text())
    pub.verify(sig, bytes.fromhex(signing.sha256_file(f)))
    f.write_bytes(b"abc" * 1000 + b"!")
    assert not signing.verify_file(pub, f)
    other = signing.generate_keypair(tmp_path / "other")
    f.write_bytes(b"abc" * 1000)
    assert not signing.verify_file(signing.load_public_key(other["public_key"]), f)


# ---------------------------------------------------------------- leak gate

def test_leak_patterns_block_and_note():
    py = (f"# talk to Alex about this\n"
          f"X = 'ops@{ORG}'\n"
          f"Y = 'ask Alex'\n"
          f"Z = '{CREDS}/token.json'\n")
    hits = lc.scan_text("m.py", py, NAMES)
    sev = {(h.line, h.pattern): h.severity for h in hits}
    assert sev[(1, "person_name")] == "note"
    assert sev[(2, "roster_domain")] == "block"
    assert sev[(3, "person_name")] == "block"
    assert sev[(4, "roster_fspath")] == "block"
    # tokens
    tok = "xox" + "b-" + "1" * 24
    assert any(h.pattern == "token_slack" for h in lc.scan_text("a.js", tok))
    assert not lc.blocking(lc.scan_text("doc.md", "Alex wrote this\n", NAMES))


def test_allowlist_requires_justification(tmp_path):
    bad = tmp_path / "a.json"
    bad.write_text(json.dumps([{"path": "x.py", "pattern": "*"}]))
    with pytest.raises(lc.AllowlistError):
        lc.load_allowlist(bad)
    good = tmp_path / "b.json"
    good.write_text(json.dumps([{"path": "conf/*.py", "pattern": "roster_domain",
                                 "justification": "fixture"}]))
    allow = lc.load_allowlist(good)
    d = tmp_path / "tree" / "conf"
    d.mkdir(parents=True)
    (d / "x.py").write_text(f"A='{ORG}'\n")
    hits = lc.scan_tree(tmp_path / "tree", allow)
    assert hits and not lc.blocking(hits)
    assert hits[0].allowed_by


def test_shipped_allowlist_is_valid():
    for e in lc.load_allowlist(lc.DEFAULT_ALLOWLIST):
        assert len(e["justification"]) > 10


# ---------------------------------------------------------------- build / verify / publish

def _build(repo, out, keys, version="2026.01.02.1", **kw):
    return nr.build(repo=repo, ref="HEAD", version=version, channel="beta",
                    key_path=Path(keys["private_key"]), out_dir=out, spa="skip",
                    allowlist=None, **kw)


def test_build_excludes_and_verifies(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    out = tmp_path / "out"
    r = _build(repo, out, keys)
    assert r["ok"] and r["signed"]
    art = Path(r["artifact"])
    assert art.name.startswith("neo-2026.01.02.1.tar")
    v = nr.verify(art, Path(keys["public_key"]))
    assert v["ok"], v
    with nr._open_stream(art)[0] as tf:  # noqa: SLF001
        names = tf.getnames()
    assert all(n.startswith("neo-2026.01.02.1") for n in names)
    joined = "\n".join(names)
    assert "app/main.py" in joined and "MANIFEST.json" in joined
    for gone in (".env", "state.db", "tests/", "skills/users", ".env.example"):
        assert gone not in joined, gone
    m = json.loads((out / "neo-2026.01.02.1.manifest.json").read_text())
    assert m["version"] == "2026.01.02.1"
    assert m["python"] == {"app": "requirements.txt"}
    assert m["source_sha"] == _git(repo, "rev-parse", "HEAD")


def test_version_immutable_and_format(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    _build(repo, tmp_path / "out", keys)
    with pytest.raises(nr.ReleaseError):
        _build(repo, tmp_path / "out", keys)
    with pytest.raises(nr.ReleaseError):
        _build(repo, tmp_path / "out", keys, version="v1")


def test_unsigned_requires_flag(tmp_path):
    repo = _mkrepo(tmp_path, CLEAN)
    with pytest.raises(nr.ReleaseError):
        nr.build(repo=repo, ref="HEAD", version="2026.01.02.1", channel="beta",
                 key_path=None, out_dir=tmp_path / "o", spa="skip", allowlist=None)


def test_leak_refuses_build(tmp_path, keys):
    files = dict(CLEAN)
    files["app/config.py"] = f"SUPPORT = 'help@{ORG}'\n"
    repo = _mkrepo(tmp_path, files)
    out = tmp_path / "out"
    with pytest.raises(nr.ReleaseError, match="LEAK GATE"):
        _build(repo, out, keys)
    assert not list(out.glob("*.tar*"))
    assert (out / "neo-2026.01.02.1.leakcheck.md").exists()


def test_tamper_and_wrong_key_fail(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    r = _build(repo, tmp_path / "out", keys)
    art = Path(r["artifact"])
    other = signing.generate_keypair(tmp_path / "other")
    assert not nr.verify(art, Path(other["public_key"]))["ok"]
    data = bytearray(art.read_bytes())
    data[len(data) // 2] ^= 0xFF
    art.write_bytes(bytes(data))
    assert not nr.verify(art, Path(keys["public_key"]))["ok"]


def test_verify_rejects_manifest_mismatch(tmp_path, keys):
    """A correctly SIGNED tarball whose contents disagree with its MANIFEST
    (an extra file smuggled in before signing) still fails verify."""
    repo = _mkrepo(tmp_path, CLEAN)
    r = _build(repo, tmp_path / "out", keys)
    art = Path(r["artifact"])
    src_tf, proc = nr._open_stream(art)  # noqa: SLF001
    members = []
    with src_tf:
        for m in src_tf:
            data = src_tf.extractfile(m).read() if m.isfile() else None
            members.append((m, data))
    if proc:
        proc.wait()
    evil = tmp_path / "evil.tar"
    with tarfile.open(evil, "w") as tf:
        for m, data in members:
            tf.addfile(m, io.BytesIO(data) if data is not None else None)
        extra = tarfile.TarInfo("neo-2026.01.02.1/app/backdoor.py")
        payload = b"import os\n"
        extra.size = len(payload)
        tf.addfile(extra, io.BytesIO(payload))
    k = signing.load_private_key(keys["private_key"])
    signing.sign_file(k, evil)
    v = nr.verify(evil, Path(keys["public_key"]))
    assert not v["ok"]


def test_publish_beta_then_stable(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    out, feed = tmp_path / "out", tmp_path / "feed"
    _build(repo, out, keys)
    kp = Path(keys["private_key"])
    with pytest.raises(nr.ReleaseError, match="never on beta"):
        nr.publish(version="2026.01.02.1", channel="stable", key_path=kp,
                   artifacts=out, feed=feed)
    r = nr.publish(version="2026.01.02.1", channel="beta", key_path=kp,
                   artifacts=out, feed=feed, published_by="ops@example.org")
    assert r["ok"]
    nr.publish(version="2026.01.02.1", channel="stable", key_path=kp,
               artifacts=out, feed=feed)
    ptr = feed / "v1" / "channels" / "stable.json"
    vc = nr.verify_channel(ptr, Path(keys["public_key"]))
    assert vc["ok"]
    p = vc["pointer"]
    for k in ("version", "url", "sha256", "sig", "manifest"):
        assert k in p
    assert p["url"].endswith("/artifacts/" + Path(p["url"]).name)
    assert (feed / "artifacts" / Path(p["url"]).name).exists()
    assert "files_sha256" not in p["manifest"]
    # artifact sig inside the pointer verifies the artifact itself
    pub = signing.load_public_key(keys["public_key"])
    assert signing.verify_digest(pub, p["sha256"], p["sig"])
    # a tampered pointer fails
    ptr.write_text(ptr.read_text().replace("2026.01.02.1", "2026.01.02.9", 1))
    assert not nr.verify_channel(ptr, Path(keys["public_key"]))["ok"]


def test_publish_refuses_downgrade(tmp_path, keys):
    files = dict(CLEAN)
    repo = _mkrepo(tmp_path, files)
    out, feed = tmp_path / "out", tmp_path / "feed"
    kp = Path(keys["private_key"])
    _build(repo, out, keys, version="2026.01.02.2")
    _build(repo, out, keys, version="2026.01.02.1")
    nr.publish(version="2026.01.02.2", channel="beta", key_path=kp, artifacts=out, feed=feed)
    with pytest.raises(nr.ReleaseError, match="refusing to move it back"):
        nr.publish(version="2026.01.02.1", channel="beta", key_path=kp, artifacts=out, feed=feed)
    nr.publish(version="2026.01.02.1", channel="beta", key_path=kp, artifacts=out,
               feed=feed, allow_downgrade=True)


def test_next_version(tmp_path):
    (tmp_path / "neo-2026.03.04.3.tar.zst").write_bytes(b"")
    assert nr.next_version(None, tmp_path, today="2026.03.04") == "2026.03.04.4"
    assert nr.next_version(None, tmp_path, today="2026.03.05") == "2026.03.05.1"


def test_cli_keygen_never_prints_key(tmp_path):
    out = subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "neo_release.py"),
                          "keygen", "--out", str(tmp_path / "k")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "PRIVATE KEY" not in out.stdout + out.stderr
    assert json.loads(out.stdout)["fingerprint"].startswith("ed25519:")


def test_tool_has_no_db_or_network_imports():
    for f in ("neo_release.py", "neo_leakcheck.py"):
        src = (REPO_ROOT / "tools" / f).read_text()
        for bad in ("sqlite3", "requests", "urllib.request", "storage", "httpx"):
            assert f"import {bad}" not in src, (f, bad)


def test_c_style_comments_are_notes_but_strings_block():
    src = ("/* design note (Alex, 2026-10-01)\n"
           " * more Alex */\n"
           "const who = 'Alex'\n"
           "{/* JSX note, Alex */}\n"
           "// Alex said\n")
    hits = {h.line: h.severity for h in lc.scan_text("x.tsx", src, NAMES) if h.pattern == "person_name"}
    assert hits == {1: "note", 2: "note", 3: "block", 4: "note", 5: "note"}
    # a domain in a comment still blocks: it ships in the bytes
    assert lc.blocking(lc.scan_text("x.css", f"/* see {ORG} */\n"))


def test_migration_plan_classifies_prompt_default_literal_docstring(tmp_path):
    body = "x " * 200
    src = (
        '"""Module doc mentioning ops@example-org.test."""\n'
        "import os\n"
        f'PROMPT = """Run triage for the owner.\n{body}\nWrite to boss@{ORG} when done."""\n'
        f'OWNER = os.environ.get("OWNER_EMAIL", "boss@{ORG}")\n'
        "def f():\n"
        f'    return "https://{ORG}/x"\n'
    )
    (tmp_path / "m.py").write_text(src)
    hits = lc.scan_tree(tmp_path)
    plan = {(u["unit"], u["kind"]) for u in lc.migration_plan(tmp_path, hits)}
    assert ("PROMPT", "prompt") in plan
    assert ("OWNER", "default") in plan
    assert ("f", "literal") in plan
    md = lc.migration_markdown(lc.migration_plan(tmp_path, hits))
    assert "org skill" in md and "org setting" in md


def test_roster_falls_back_to_installed_default(tmp_path, monkeypatch):
    """The web-launched publisher job has no NEO_LEAK_ROSTER in its env; a
    roster installed at DEFAULT_ROSTER must still load, or Cut beta refuses."""
    monkeypatch.delenv("NEO_LEAK_ROSTER", raising=False)
    default = tmp_path / "leak_roster.txt"
    monkeypatch.setattr(lc, "DEFAULT_ROSTER", default)
    lc._ROSTER_CACHE.clear()
    assert lc.load_roster() is None
    assert nr.roster_loaded() is False
    default.write_text("person: Alex Example\n" + ROSTER_TEXT)
    assert lc.load_roster() is not None
    assert nr.roster_loaded() is True
    # an explicit env still wins over the default
    other = tmp_path / "other.txt"
    other.write_text("person: Blair Example\n")
    monkeypatch.setenv("NEO_LEAK_ROSTER", str(other))
    assert lc.load_roster().source == str(other)


# ------------------------------------------------- one-line installer emission

FEED_URL = "https://updates.example.org/api/neo/feed"


def _key(keys):
    return signing.load_private_key(keys["private_key"])


def test_bootstrap_render_embeds_the_trust_root_and_is_deterministic(keys):
    from neo.release import bootstrap

    pem = Path(keys["public_key"]).read_bytes()
    a, b = bootstrap.render(FEED_URL, pem), bootstrap.render(FEED_URL, pem)
    assert a == b
    assert "@@NEO_" not in a
    assert f"'{FEED_URL}'" in a
    assert pem.decode().strip() in a
    assert signing.fingerprint(pem) in a
    # the README's "verify before you run" command finds exactly that fingerprint
    shown = subprocess.run(["grep", "-m1", "^#   publisher key"], input=a.encode(),
                           capture_output=True).stdout.decode()
    assert shown.split() == ["#", "publisher", "key", signing.fingerprint(pem)], shown
    readme = (Path(__file__).resolve().parents[3] / "neo" / "install" / "README.md").read_text()
    assert "grep -m1 '^#   publisher key' install.sh" in readme
    # function-only body: the LAST line is the only thing that executes
    assert a.rstrip("\n").splitlines()[-1] == '{ main "$@"; }'
    assert "set -euo pipefail" in a and "umask 077" in a
    # TLS: no way to switch verification off
    code = "\n".join(ln for ln in a.splitlines() if not ln.lstrip().startswith("#"))
    for bad in (" -k ", "--insecure", "skip-verify", "SKIP_VERIFY", "NO_VERIFY", "http://"):
        assert bad not in code, bad
    assert "--proto '=https' --tlsv1.2" in a
    assert bash_syntax_ok(a)


def bash_syntax_ok(text: str) -> bool:
    return subprocess.run(["bash", "-n"], input=text.encode(), capture_output=True).returncode == 0


@pytest.mark.parametrize("url", [
    "http://updates.example.org/api/neo/feed", "updates.example.org/api/neo/feed",
    "https://updates.example.org/api/neo/feed'; rm -rf /; '",
    "https://updates.example.org/$(id)", "https://up dates.example.org/x", "",
])
def test_bootstrap_refuses_a_non_https_or_malformed_feed(keys, url):
    from neo.release import bootstrap

    with pytest.raises(bootstrap.BootstrapError):
        bootstrap.render(url, Path(keys["public_key"]).read_bytes())


def test_bootstrap_feed_url_for_host():
    from neo.release import bootstrap

    assert bootstrap.feed_url_for_host("Updates.Example.org") == FEED_URL
    assert bootstrap.feed_url_for_host("https://updates.example.org/") == FEED_URL
    with pytest.raises(bootstrap.BootstrapError):
        bootstrap.feed_url_for_host("http://updates.example.org")
    with pytest.raises(bootstrap.BootstrapError):
        bootstrap.feed_url_for_host("updates.example.org/evil")


def test_bootstrap_emit_writes_signed_checksummed_script(tmp_path, keys):
    from neo.release import bootstrap

    d = tmp_path / "feed"
    res = bootstrap.emit(d, feed_url=FEED_URL, key=_key(keys))
    script = (d / "install.sh").read_bytes()
    sha = signing.sha256_bytes(script)
    assert res["sha256"] == sha
    assert (d / "install.sh.sha256").read_text() == f"{sha}  install.sh\n"
    # `sha256sum -c` accepts it as published
    ok = subprocess.run(["sha256sum", "-c", "install.sh.sha256"], cwd=d, capture_output=True)
    assert ok.returncode == 0, ok.stderr
    pub = signing.load_public_key(keys["public_key"])
    assert signing.verify_bytes(pub, script, (d / "install.sh.sig").read_text().strip())
    assert res["fingerprint"] == signing.fingerprint(Path(keys["public_key"]).read_bytes())
    st = bootstrap.status(d)
    assert st["present"] and st["consistent"] and st["sha256"] == sha
    # a hand edit shows up as inconsistent, not as a reassuring checksum
    (d / "install.sh").write_bytes(script + b"# edited\n")
    st = bootstrap.status(d)
    assert not st["consistent"] and st["sha256"] != sha
    assert bootstrap.status(tmp_path / "nothing") == {"present": False}


def test_publish_emits_bootstrap_and_dates_the_pointer(tmp_path, keys):
    import time as _t

    repo = _mkrepo(tmp_path, CLEAN)
    out, feed = tmp_path / "out", tmp_path / "feed"
    _build(repo, out, keys)
    kp = Path(keys["private_key"])
    r = nr.publish(version="2026.01.02.1", channel="beta", key_path=kp, artifacts=out,
                   feed=feed, bootstrap_feed_url=FEED_URL, pointer_ttl_days=30)
    assert r["bootstrap"]["sha256"] == signing.sha256_file(feed / "install.sh")
    p = nr.verify_channel(feed / "v1" / "channels" / "beta.json", Path(keys["public_key"]))
    assert p["ok"]
    ptr = p["pointer"]
    assert isinstance(ptr["issued_at"], int) and abs(ptr["issued_at"] - _t.time()) < 120
    assert ptr["expires_at"] == ptr["issued_at"] + 30 * 86400
    # no TTL: issued_at only
    _build(repo, out, keys, version="2026.01.02.2")
    nr.publish(version="2026.01.02.2", channel="beta", key_path=kp, artifacts=out, feed=feed)
    ptr = json.loads((feed / "v1" / "channels" / "beta.json").read_text())
    assert "issued_at" in ptr and "expires_at" not in ptr


def test_publish_refuses_an_http_bootstrap_feed_before_publishing(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    out, feed = tmp_path / "out", tmp_path / "feed"
    _build(repo, out, keys)
    with pytest.raises(nr.ReleaseError, match="HTTPS"):
        nr.publish(version="2026.01.02.1", channel="beta", key_path=Path(keys["private_key"]),
                   artifacts=out, feed=feed, bootstrap_feed_url="http://updates.example.org")
    assert not (feed / "v1" / "channels" / "beta.json").exists()
    assert not (feed / "install.sh").exists()


def test_emit_bootstrap_cli(tmp_path, keys):
    rc = nr.main(["emit-bootstrap", "--feed", str(tmp_path / "f"), "--feed-url", FEED_URL,
                  "--key", keys["private_key"]])
    assert rc == 0
    assert (tmp_path / "f" / "install.sh.sig").exists()


def test_release_job_passes_the_feed_host_through(monkeypatch):
    from neo.release import job

    monkeypatch.setenv("NEO_FEED_HOST", "updates.example.org")
    assert job.bootstrap_feed_url() == FEED_URL
    assert job._bootstrap_args() == ["--bootstrap-feed-url", FEED_URL]
    monkeypatch.setenv("NEO_FEED_HOST", "")
    monkeypatch.setattr("neo.core.public_urls._get", lambda k: "")
    assert job.bootstrap_feed_url() is None and job._bootstrap_args() == []


# ---------------------------------------------------------------- desktop app
# Every instance but the publisher's 404'd on its own
# "install the desktop app" command — the release dropped
# the static desktop dir and carried no app. A release now ships the
# installers and, with --desktop DIR, the prebuilt NEUTRAL app.

def _desk_tgz(path: Path, top: str, files: dict[str, str]) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for rel, body in files.items():
            data = body.encode()
            ti = tarfile.TarInfo(f"{top}/{rel}")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


def _desk_dir(tmp: Path, app_js: str = "module.exports = 1;\n") -> Path:
    d = tmp / "desk"
    d.mkdir()
    mac = {"Contents/Info.plist": "<plist>Neo</plist>",
           "Contents/Resources/app/main.js": app_js,
           "Contents/Frameworks/Electron Framework": f"runtime help@{ORG}"}
    _desk_tgz(d / "Neo-0.7.0-arm64.tgz", "Neo.app", mac)
    _desk_tgz(d / "Echo-0.7.0-arm64.tgz", "Echo.app", mac)
    (d / "Neo-mac-AppleSilicon.tgz").write_bytes((d / "Neo-0.7.0-arm64.tgz").read_bytes())
    (d / "notes.txt").write_text("not an asset")
    (d / "manifest.json").write_text(json.dumps({
        "version": "0.7.0",
        "mac": {"version": "0.7.0", "arm64": "/static/desktop/Echo-0.7.0-arm64.tgz",
                "neo": {"arm64": "/static/desktop/Neo-0.7.0-arm64.tgz"}}}))
    return d


def _names(art: Path) -> list[str]:
    with nr._open_stream(art)[0] as tf:  # noqa: SLF001
        return tf.getnames()


def test_release_ships_the_desktop_installers(tmp_path, keys):
    files = dict(CLEAN)
    files["neo/web/static/desktop/install.sh"] = "SERVER=__NEO_SERVER__\n"
    files["desktop/main.js"] = "source, built separately\n"
    repo = _mkrepo(tmp_path, files)
    r = _build(repo, tmp_path / "out", keys)
    joined = "\n".join(_names(Path(r["artifact"])))
    assert "neo/web/static/desktop/install.sh" in joined
    assert "desktop/main.js" not in joined          # the source still does not ship


def test_desktop_in_package_ships_the_neutral_app(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    r = _build(repo, tmp_path / "out", keys, desktop=_desk_dir(tmp_path), desktop_in_package=True)
    names = _names(Path(r["artifact"]))
    shipped = {n.rsplit("/", 1)[-1] for n in names if "/neo/web/static/desktop/" in n}
    assert shipped == {"manifest.json", "Neo-0.7.0-arm64.tgz", "Echo-0.7.0-arm64.tgz",
                       "Neo-mac-AppleSilicon.tgz"}
    m = json.loads((tmp_path / "out" / "neo-2026.01.02.1.manifest.json").read_text())
    assert m["desktop"]["version"] == "0.7.0"
    assert nr.verify(Path(r["artifact"]), Path(keys["public_key"]))["ok"]


def test_desktop_app_code_is_leak_scanned(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path, app_js=f"const HOST = 'https://neo.{ORG}';\n")
    with pytest.raises(nr.ReleaseError, match="LEAK GATE"):
        _build(repo, tmp_path / "out", keys, desktop=desk)
    report = (tmp_path / "out" / "neo-2026.01.02.1.leakcheck.md").read_text()
    assert "Neo-0.7.0-arm64.tgz!Neo.app/Contents/Resources/app/main.js" in report


def test_desktop_manifest_must_match_its_assets(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    (desk / "Echo-0.7.0-arm64.tgz").unlink()
    with pytest.raises(nr.ReleaseError, match="not there"):
        _build(repo, tmp_path / "out", keys, desktop=desk)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(nr.ReleaseError, match="manifest.json"):
        _build(repo, tmp_path / "out2", keys, desktop=empty)


def _desk_zip(path: Path, files: dict[str, str]) -> None:
    import zipfile
    with zipfile.ZipFile(path, "w") as zf:
        for rel, body in files.items():
            zf.writestr(rel, body)
        link = zipfile.ZipInfo("Neo.app/Contents/Frameworks/Current")
        link.create_system = 3
        link.external_attr = 0o120755 << 16          # a symlink: never scanned/extracted
        zf.writestr(link, "A")


def test_release_ships_the_mac_zip_and_build_info(tmp_path, keys):
    """The signed Neo.app .zip (the browser download)
    and desktop-build.json ride along with the .tgz files."""
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    _desk_zip(desk / "Neo-mac-AppleSilicon.zip",
              {"Neo.app/Contents/Info.plist": "<plist>Neo</plist>",
               "Neo.app/Contents/Resources/app/main.js": "module.exports = 1;\n"})
    (desk / "desktop-build.json").write_text(json.dumps(
        {"version": "0.7.0", "mac_signature": "adhoc", "mac_notarized": False,
         "gatekeeper_steps": True, "mac_zip": {"arm64": "Neo-mac-AppleSilicon.zip"}}))
    r = _build(repo, tmp_path / "out", keys, desktop=desk, desktop_in_package=True)
    shipped = {n.rsplit("/", 1)[-1] for n in _names(Path(r["artifact"]))
               if "/neo/web/static/desktop/" in n}
    assert {"Neo-mac-AppleSilicon.zip", "desktop-build.json"} <= shipped


# By default the package carries a signed LIST and the files are a second part.

def _listed(art: Path) -> dict:
    with nr._open_stream(art)[0] as tf:  # noqa: SLF001
        for ti in tf:
            if ti.name.endswith("neo/web/static/desktop/downloads.json"):
                return json.loads(tf.extractfile(ti).read())
    raise AssertionError("no downloads.json in the package")


def _publish(tmp_path, keys, version="2026.01.02.1", **kw):
    return nr.publish(version=version, channel="beta", key_path=Path(keys["private_key"]),
                      artifacts=tmp_path / "out", feed=tmp_path / "feed", **kw)


def test_release_lists_the_apps_and_puts_the_files_beside_it(tmp_path, keys):
    from neo.core import desktop_files as df
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    (desk / "manifest.json.sig").write_text("sig\n")
    r = _build(repo, tmp_path / "out", keys, desktop=desk)
    shipped = {n.rsplit("/", 1)[-1] for n in _names(Path(r["artifact"]))
               if "/neo/web/static/desktop/" in n}
    assert shipped == {"manifest.json", "manifest.json.sig", "downloads.json"}
    doc = _listed(Path(r["artifact"]))
    files = df.parse_list(doc)
    assert files == doc["files"] and set(files) == {
        "Neo-0.7.0-arm64.tgz", "Echo-0.7.0-arm64.tgz", "Neo-mac-AppleSilicon.tgz"}
    e = files["Neo-0.7.0-arm64.tgz"]
    raw = (desk / "Neo-0.7.0-arm64.tgz").read_bytes()
    assert e == {"platform": "mac", "arch": "arm64", "version": "0.7.0", "size": len(raw),
                 "sha256": hashlib.sha256(raw).hexdigest(), "path": f"v1/desktop/{e['sha256']}"}
    # two names of one file: stored once
    assert files["Neo-mac-AppleSilicon.tgz"]["sha256"] == e["sha256"]
    assert {p.name for p in (tmp_path / "out/desktop").iterdir()} == {
        x["sha256"] for x in files.values()}
    v = nr.verify(Path(r["artifact"]), Path(keys["public_key"]))
    assert v["ok"] and v["desktop"]["downloads"] == files


def test_publish_puts_every_listed_file_on_the_feed(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    r = _build(repo, tmp_path / "out", keys, desktop=_desk_dir(tmp_path))
    _publish(tmp_path, keys)
    on_feed = tmp_path / "feed/v1/desktop"
    for e in _listed(Path(r["artifact"]))["files"].values():
        assert hashlib.sha256((on_feed / e["sha256"]).read_bytes()).hexdigest() == e["sha256"]
    # a second release of the same apps needs no second copy in the build output
    shutil.rmtree(tmp_path / "out/desktop")
    _publish(tmp_path, keys)


@pytest.mark.parametrize("how", ["missing", "differs", "cut"])
def test_publish_refuses_when_a_listed_file_is_missing_or_differs(tmp_path, keys, how):
    repo = _mkrepo(tmp_path, CLEAN)
    _build(repo, tmp_path / "out", keys, desktop=_desk_dir(tmp_path))
    f = sorted((tmp_path / "out/desktop").iterdir())[0]
    if how == "missing":
        f.unlink()
    else:
        f.write_bytes(b"x" * f.stat().st_size if how == "differs" else f.read_bytes()[:-1])
    with pytest.raises(nr.ReleaseError, match="lists"):
        _publish(tmp_path, keys)
    assert not (tmp_path / "feed/v1/channels/beta.json").exists()


def test_build_refuses_a_file_its_manifest_describes_differently(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    mf = json.loads((desk / "manifest.json").read_text())
    mf["files"] = {"Neo-0.7.0-arm64.tgz": {"sha256": "0" * 64, "size": 1}}
    (desk / "manifest.json").write_text(json.dumps(mf))
    with pytest.raises(nr.ReleaseError, match="not the file"):
        _build(repo, tmp_path / "out", keys, desktop=desk)


def test_a_leaking_app_leaves_no_files_beside_the_package(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    with pytest.raises(nr.ReleaseError, match="LEAK GATE"):
        _build(repo, tmp_path / "out", keys,
               desktop=_desk_dir(tmp_path, app_js=f"const HOST = 'https://neo.{ORG}';\n"))
    assert not (tmp_path / "out/desktop").exists()


def test_desktop_zip_code_is_leak_scanned(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    _desk_zip(desk / "Neo-mac-Intel.zip",
              {"Neo.app/Contents/Info.plist": "<plist>Neo</plist>",
               "Neo.app/Contents/Resources/app/main.js": f"const H = 'https://neo.{ORG}';\n"})
    with pytest.raises(nr.ReleaseError, match="LEAK GATE"):
        _build(repo, tmp_path / "out", keys, desktop=desk)
    report = (tmp_path / "out" / "neo-2026.01.02.1.leakcheck.md").read_text()
    assert "Neo-mac-Intel.zip!Neo.app/Contents/Resources/app/main.js" in report


def test_desktop_build_info_must_match_its_zips(tmp_path, keys):
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    (desk / "desktop-build.json").write_text(json.dumps(
        {"mac_zip": {"x64": "Neo-mac-Intel.zip"}}))
    with pytest.raises(nr.ReleaseError, match="not there"):
        _build(repo, tmp_path / "out", keys, desktop=desk)


@pytest.mark.parametrize("name", ["server-default.json", "Server-Default.JSON"])
@pytest.mark.parametrize("kind", ["tgz", "zip"])
def test_a_desktop_app_stamped_with_a_server_address_is_refused(tmp_path, keys, kind, name):
    """A build stamped with one server's address would send everybody's app there."""
    repo = _mkrepo(tmp_path, CLEAN)
    desk = _desk_dir(tmp_path)
    inner = f"Contents/Resources/app/{name}"
    stamp = json.dumps({"server": "https://neo.example.com"})
    if kind == "tgz":
        _desk_tgz(desk / "Neo-0.7.0-arm64.tgz", "Neo.app",
                  {"Contents/Info.plist": "<plist>Neo</plist>", inner: stamp})
    else:
        _desk_zip(desk / "Neo-mac-AppleSilicon.zip", {f"Neo.app/{inner}": stamp})
    with pytest.raises(nr.ReleaseError, match="(?i)server-default"):
        _build(repo, tmp_path / "out", keys, desktop=desk)
