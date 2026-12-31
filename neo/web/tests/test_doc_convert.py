"""Office documents are converted in the root launcher's sandbox or not at all."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

from neo.domain import app_launch, app_runner, doc_convert

REPO = Path(__file__).resolve().parents[3]
RUN_ID = "doc_preview-1700000000-0a1b2c3d"


@pytest.fixture()
def L():
    spec = importlib.util.spec_from_file_location("_dc_launcher", REPO / "tools/app_launcher_root.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture()
def launcher(tmp_path, monkeypatch):
    """An installed launcher of the right version, and no process started by anyone."""
    f = tmp_path / "neo_app_launcher"
    f.write_bytes((REPO / "tools/app_launcher_root.py").read_bytes())
    monkeypatch.setattr(app_launch, "LAUNCHER", f)
    monkeypatch.setattr(doc_convert, "_failed", {})
    monkeypatch.setattr(doc_convert, "_failed_for", {})
    monkeypatch.setattr(app_runner, "RUNS_ROOT", tmp_path / "app-runs")
    monkeypatch.setattr(doc_convert.shutil, "which", lambda *a, **k: "/usr/bin/soffice")

    def no(*a, **k):
        raise AssertionError(f"started outside the launcher: {a}")
    monkeypatch.setattr(subprocess, "run", no)
    monkeypatch.setattr(subprocess, "Popen", no)
    return f


def _answer(monkeypatch, rc=0, err="", make=None):
    seen = []

    def launch(run_dir, *, timeout_s, proxy_url, argv0=None):
        seen.append({"dir": run_dir, "limit": timeout_s, "proxy": proxy_url, "argv0": argv0,
                     "files": sorted(p.name for p in (run_dir / "files").iterdir())})
        if make:
            make(run_dir / "scratch")
        return subprocess.CompletedProcess([], rc, "", err)
    monkeypatch.setattr(app_launch, "launch", launch)
    return seen


def test_a_run_without_a_network_has_none(L):
    assert L.validate([RUN_ID, "100", "none"]) == (RUN_ID, 100, None, "none")
    for bad in ("None", "none ", "none\n", "", "none:1"):
        with pytest.raises(L.Refused):
            L.validate([RUN_ID, "100", bad])
    cfg = {"data": "/d/neo", "venv": "/v", "harness": "/h", "browsers": "/b", "hide": ["/etc/x"],
           "without": [], "python": "/v/p"}
    with_net = L.unit_argv(cfg, "u-1", RUN_ID, 100, "127.88.3.4", 40123, "/s")
    argv = L.unit_argv(cfg, "u-1", RUN_ID, 100, None, "none", "/s")
    assert "PrivateNetwork=yes" in argv and "IPAddressDeny=any" in argv
    assert not [a for a in argv if "IPAddressAllow" in a or "PROXY" in a.upper()]
    # Nothing else of the sandbox changes.
    assert [a for a in with_net if a not in argv and "127.88.3.4" not in a] == [
        "Environment=NO_PROXY=127.0.0.1,localhost"]
    assert {"MemoryMax=2G", "RuntimeMaxSec=100", "TemporaryFileSystem=/d/neo", "--uid=u-1"} <= set(argv)


def test_the_launch_call_says_none():
    r = app_launch.launch(Path("/x") / RUN_ID, timeout_s=5, proxy_url=None,
                          argv0=("/bin/sh", "-c", 'echo "$#|$3"', "sh"))
    assert r.stdout.strip() == "3|none"


def test_it_goes_through_the_launcher_without_a_network(launcher, monkeypatch):
    seen = _answer(monkeypatch, make=lambda s: (s / "document.pdf").write_bytes(b"%PDF-1.7 x"))
    assert doc_convert.to_pdf(".docx", b"doc") == b"%PDF-1.7 x"
    assert seen[0]["proxy"] is None and seen[0]["limit"] == doc_convert.LIMIT_S
    assert seen[0]["files"] == ["document.docx"]
    assert not seen[0]["dir"].exists()


def test_root_calls_the_same_launcher(launcher, monkeypatch):
    monkeypatch.setattr(app_launch.os, "geteuid", lambda: 0)
    seen = _answer(monkeypatch, make=lambda s: (s / "document.pdf").write_bytes(b"%PDF-1"))
    doc_convert.to_pdf(".docx", b"doc")
    assert seen[0]["argv0"] == (str(launcher),)


def test_missing_or_old_launcher_means_no_conversion(launcher, monkeypatch):
    seen = _answer(monkeypatch)
    launcher.write_text("#!/x\nVERSION = 2\n")
    with pytest.raises(doc_convert.NotConverted, match="too old"):
        doc_convert.to_pdf(".docx", b"doc")
    launcher.unlink()
    with pytest.raises(doc_convert.NotConverted, match="not installed"):
        doc_convert.to_pdf(".docx", b"doc")
    assert seen == []


@pytest.mark.parametrize("rc,err,text", [
    (78, "neo-app-launcher: refused: all busy\n", "all busy"), (124, "", "too long"),
    (70, "x", "could not be converted"), (0, "", "could not be converted")])
def test_a_failed_run_is_a_reason(launcher, monkeypatch, rc, err, text):
    seen = _answer(monkeypatch, rc, err)
    with pytest.raises(doc_convert.NotConverted, match=text):
        doc_convert.to_pdf(".docx", b"doc")
    assert not seen[0]["dir"].exists()
    assert doc_convert._one.acquire(blocking=False)   # the next one is not locked out
    doc_convert._one.release()


def test_a_document_that_failed_is_not_tried_again_at_once(launcher, monkeypatch):
    _answer(monkeypatch, rc=124)
    with pytest.raises(doc_convert.NotConverted, match="too long"):
        doc_convert.to_pdf(".docx", b"slow")
    monkeypatch.setattr(app_launch, "launch", lambda *a, **k: pytest.fail("tried again"))
    with pytest.raises(doc_convert.NotConverted, match="too long"):
        doc_convert.to_pdf(".docx", b"slow")
    # Another document, and this one after a while, are.
    _answer(monkeypatch, make=lambda d: (d / "document.pdf").write_bytes(b"%PDF-1.7 x"))
    assert doc_convert.to_pdf(".docx", b"other") == b"%PDF-1.7 x"
    monkeypatch.setattr(doc_convert, "FAILED_S", 0)
    assert doc_convert.to_pdf(".docx", b"slow") == b"%PDF-1.7 x"


def test_one_person_cannot_keep_the_only_place(launcher, monkeypatch):
    _answer(monkeypatch, rc=124)
    for n in range(doc_convert.FAILS):
        with pytest.raises(doc_convert.NotConverted, match="too long"):
            doc_convert.to_pdf(".docx", b"slow %d" % n, "a@example.com")
    with pytest.raises(doc_convert.NotConverted, match="several of your"):
        doc_convert.to_pdf(".docx", b"slow again", "a@example.com")

    def second(d):
        with pytest.raises(doc_convert.NotConverted, match="another document of yours"):
            doc_convert.to_pdf(".docx", b"x", "b@example.com")
        (d / "document.pdf").write_bytes(b"%PDF-1.7 x")
    _answer(monkeypatch, make=second)
    assert doc_convert.to_pdf(".docx", b"good", "b@example.com") == b"%PDF-1.7 x"
    assert not doc_convert._asking


def test_what_the_server_lacks_is_not_held_against_the_document(launcher, monkeypatch):
    _answer(monkeypatch, rc=1, err="RuntimeError: " + doc_convert._NO_WALL)
    assert doc_convert._NO_WALL in doc_convert._SCRIPT
    with pytest.raises(doc_convert.NotConverted, match="take the network away"):
        doc_convert.to_pdf(".docx", b"doc", "a@example.com")
    assert not doc_convert._failed and not doc_convert._failed_for


def test_few_wait_and_the_rest_are_told_at_once(launcher, monkeypatch):
    import threading
    import time
    monkeypatch.setattr(doc_convert, "WAIT_S", 3)
    said = []

    def ask(n):
        try:
            doc_convert.to_pdf(".docx", b"%d" % n)
        except doc_convert.NotConverted as e:
            said.append((time.monotonic() - t0, str(e)))
    with doc_convert._one:
        t0 = time.monotonic()
        ts = [threading.Thread(target=ask, args=(n,)) for n in range(12)]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
    assert len(said) == 12 and all("another document" in s for _, s in said)
    assert sum(1 for t, _ in said if t < 2) == 9, said


def test_only_a_plain_pdf_comes_back(launcher, monkeypatch, tmp_path):
    (tmp_path / "secret").write_bytes(b"%PDF-secret")
    for make in (lambda s: (s / "document.pdf").symlink_to(tmp_path / "secret"),
                 lambda s: (s / "document.pdf").write_bytes(b"<html>")):
        _answer(monkeypatch, make=make)
        with pytest.raises(doc_convert.NotConverted):
            doc_convert.to_pdf(".docx", b"doc")


@pytest.mark.parametrize("ext", ["", ".do/x", ".DOC", "docx", ".docx\n", "../x"])
def test_the_name_is_ours(launcher, ext):
    with pytest.raises(doc_convert.NotConverted):
        doc_convert.to_pdf(ext, b"doc")


def test_settings_say_what_is_missing(launcher):
    from neo.web.routes import neo_updates
    assert neo_updates.documents() == {"on": True, "why": None}
    launcher.unlink()
    d = neo_updates.documents()
    assert d["on"] is False and "not installed" in d["why"]


def test_nothing_else_in_neo_starts_soffice():
    hits = [str(p.relative_to(REPO)) for top in ("neo", "tools") for p in (REPO / top).rglob("*.py")
            if "tests" not in p.parts and '"soffice"' in p.read_text(errors="replace")]
    assert hits == ["neo/domain/doc_convert.py"]
