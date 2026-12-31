"""An Office file from a stranger is turned into a PDF on our server. It may
name its pictures by address, and must not make the server fetch them from the
network: our own inner services answer there. The sandbox of doc_convert.py has no
network and none of our files (test_doc_convert.py); here LibreOffice really runs,
WITH a network, to show that its own settings already keep it from asking."""
from __future__ import annotations

import http.server
import io
import shutil
import sys
import threading
import types
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.domain import doc_convert  # noqa: E402

needs_office = pytest.mark.skipif(shutil.which("soffice") is None,
                                  reason="LibreOffice not installed")


def _odt(address: str) -> bytes:
    ns = "urn:oasis:names:tc:opendocument:xmlns:"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        z.writestr("META-INF/manifest.xml",
                   f'<manifest:manifest xmlns:manifest="{ns}manifest:1.0">'
                   '<manifest:file-entry manifest:full-path="/" manifest:media-type='
                   '"application/vnd.oasis.opendocument.text"/><manifest:file-entry '
                   'manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                   '</manifest:manifest>')
        z.writestr("content.xml",
                   f'<office:document-content xmlns:office="{ns}office:1.0" '
                   f'xmlns:text="{ns}text:1.0" xmlns:draw="{ns}drawing:1.0" '
                   f'xmlns:svg="{ns}svg-compatible:1.0" '
                   'xmlns:xlink="http://www.w3.org/1999/xlink" office:version="1.2">'
                   '<office:body><office:text><text:p>hello<draw:frame svg:width="5cm" '
                   f'svg:height="5cm"><draw:image xlink:href="{address}" '
                   'xlink:type="simple"/></draw:frame></text:p></office:text>'
                   '</office:body></office:document-content>')
    return buf.getvalue()


def _flat(address: str) -> bytes:
    """An ODF document as one XML file, its picture named by a paragraph's style."""
    ns = "urn:oasis:names:tc:opendocument:xmlns:"
    return (f'<?xml version="1.0"?><office:document xmlns:office="{ns}office:1.0" '
            f'xmlns:text="{ns}text:1.0" xmlns:style="{ns}style:1.0" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" office:version="1.2" '
            'office:mimetype="application/vnd.oasis.opendocument.text"><office:automatic-styles>'
            '<style:style style:name="P1" style:family="paragraph"><style:paragraph-properties>'
            f'<style:background-image xlink:href="{address}" xlink:type="simple"/>'
            '</style:paragraph-properties></style:style></office:automatic-styles><office:body>'
            '<office:text><text:p text:style-name="P1">hello</text:p></office:text>'
            '</office:body></office:document>').encode()


def _rtf(address: str) -> bytes:
    where = address.removeprefix("file://")
    return (r'{\rtf1 hello {\field{\*\fldinst INCLUDEPICTURE "' + where + r'"}{\fldrslt x}}}').encode()


def _page(inside: str):
    """LibreOffice goes by what a file holds: a web page named .docx opens as a web page."""
    return lambda address: f"<html>{inside.format(address)}<p>hello</p></html>".encode()


FILES = {
    "a.odt": _odt, "flat.odt": _flat, "a.rtf": _rtf,
    "background.docx": _page('<body background="{}">'),
    "button.doc": _page('<body><input type="image" src="{}">'),
    "style.docx": _page('<head><link rel="stylesheet" href="{}"></head><body>'),
}


def _inside(tmp_path, monkeypatch, name: str, raw: bytes, others: str = "") -> Path:
    """What runs in the sandbox, run here. ``others``: network cards it finds."""
    where: dict = {}
    exec(compile(doc_convert._SCRIPT, "script.py", "exec"), where)  # noqa: S102 - our own text
    real = open

    def opened(path, *a, **k):
        if path == "/proc/self/net/dev":
            return io.StringIO("Inter-| Receive\n face |bytes\n    lo: 0 0\n" + others)
        return real(path, *a, **k)
    where["open"] = opened
    monkeypatch.setenv("ECHO_APP_RUN_DIR", str(tmp_path))
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / name).write_bytes(raw)
    app = types.SimpleNamespace(params={"file": name, "profile": doc_convert._NO_LINKS},
                                scratch=tmp_path / "scratch")
    app.scratch.mkdir()
    where["run"](app)
    return app.scratch / "document.pdf"


@needs_office
@pytest.mark.parametrize("name", FILES)
def test_a_document_cannot_make_the_server_fetch_an_address(tmp_path, monkeypatch, name):
    asked = []

    class Inner(http.server.BaseHTTPRequestHandler):
        def _any(self):
            asked.append(self.command)
            self.send_response(200)
            self.end_headers()
        do_GET = do_HEAD = do_OPTIONS = _any

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Inner)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        pdf = _inside(tmp_path, monkeypatch, "document" + Path(name).suffix,
                      FILES[name](f"http://127.0.0.1:{srv.server_port}/x.png")).read_bytes()
    finally:
        srv.shutdown()
        srv.server_close()
    assert pdf[:5] == b"%PDF-"      # the document itself still shows
    assert asked == []


def test_with_a_network_nothing_is_converted(tmp_path, monkeypatch):
    """systemd leaves out a private network it cannot make, without an error."""
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("converted all the same"))
    with pytest.raises(RuntimeError, match=doc_convert._NO_WALL):
        _inside(tmp_path, monkeypatch, "document.docx", b"x", "  eth0: 5 5\n")


def test_our_settings_do_not_go_to_the_converter(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setenv("SOME_SERVICE_KEY", "not-for-a-strangers-file")
    seen = {}

    def started(*a, **k):
        seen.update(k["env"])
        raise OSError("not started")
    monkeypatch.setattr(subprocess, "run", started)
    with pytest.raises(OSError):
        _inside(tmp_path, monkeypatch, "document.docx", b"x")
    assert set(seen) == {"PATH", "HOME", "LANG"}
