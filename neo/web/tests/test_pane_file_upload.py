"""A file input in the streamed pane must accept a file from the VIEWER's device.

The native chooser opened on the machine running the
browser, so nothing could be uploaded. The pane now relays the page's file
chooser to the viewer and sets the picked files as in-memory payloads."""
import asyncio
import base64
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web.routes import browser_session as bs  # noqa: E402


class FakeChooser:
    def __init__(self, multiple=True, fail=False):
        self.multiple = multiple
        self.fail = fail
        self.got = None

    def is_multiple(self):
        return self.multiple

    async def set_files(self, files):
        if self.fail:
            raise RuntimeError("detached")
        self.got = files


def _f(name="report.pdf", data=b"%PDF-1.4 hi", mime="application/pdf"):
    return {"name": name, "mime": mime, "b64": base64.b64encode(data).decode()}


def test_files_reach_the_chooser_the_page_opened():
    fc = FakeChooser()
    holder = {"file_chooser": fc}
    res = asyncio.run(bs._pane_deliver_files(holder, {"files": [_f()]}))
    assert res == {"t": "files_result", "ok": True, "n": 1, "names": ["report.pdf"]}
    assert fc.got == [{"name": "report.pdf", "mimeType": "application/pdf",
                       "buffer": b"%PDF-1.4 hi"}]
    # one chooser, one answer
    assert "file_chooser" not in holder
    again = asyncio.run(bs._pane_deliver_files(holder, {"files": [_f()]}))
    assert again["ok"] is False and again["error"] == "no_chooser"


def test_client_directories_are_stripped_from_names():
    out, err = bs._pane_file_payloads([_f(name="C:\\Users\\x\\scan.png")])
    assert err is None and out[0]["name"] == "scan.png"
    out, err = bs._pane_file_payloads([_f(name="/private/var/a/photo.jpg")])
    assert err is None and out[0]["name"] == "photo.jpg"


def test_bad_and_oversized_input_is_refused():
    assert bs._pane_file_payloads([])[1] == "no_files"
    assert bs._pane_file_payloads([{"name": "a", "b64": "%%%"}])[1] == "bad_file"
    assert bs._pane_file_payloads([{"name": "", "b64": "aGk="}])[1] == "bad_file"
    assert bs._pane_file_payloads([_f()] * (bs.PANE_UPLOAD_MAX_FILES + 1))[1] == "too_many_files"
    big = b"x" * (bs.PANE_UPLOAD_MAX_BYTES + 1)
    assert bs._pane_file_payloads([_f(data=big)])[1] == "too_large"


def test_single_file_input_gets_one_file_and_page_errors_are_reported():
    fc = FakeChooser(multiple=False)
    res = asyncio.run(bs._pane_deliver_files({"file_chooser": fc},
                                             {"files": [_f("a.txt"), _f("b.txt")]}))
    assert res["ok"] and res["names"] == ["a.txt"] and len(fc.got) == 1
    res = asyncio.run(bs._pane_deliver_files({"file_chooser": FakeChooser(fail=True)},
                                             {"files": [_f()]}))
    assert res == {"t": "files_result", "ok": False, "error": "page_refused"}


def test_the_pane_listens_for_file_choosers_and_files_messages():
    src = pathlib.Path(bs.__file__).read_text()
    assert 'p.on("filechooser", _on_chooser)' in src
    assert 't == "files"' in src and 't == "files_cancel"' in src
