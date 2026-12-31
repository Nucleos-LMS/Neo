"""The browser pane: a thread link opened as a live, co-drivable browser.

Platform "web" is the streamed browser-session
engine started on a clicked URL. It must only start on an http(s) link,
never offer a sign-in capture, and tell a turn (by task) which tab its
requester's pane is showing — and only that requester.
"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402


@pytest.mark.parametrize("raw", [
    "https://login.microsoft.com/device", "http://example.com/a?b=1",
])
def test_start_url_accepts_http_links(raw):
    assert bs._web_start_url(raw) == raw


@pytest.mark.parametrize("raw", [
    None, "", "example.com", "apple developer login", "javascript:alert(1)",
    "file:///etc/passwd", "chrome://settings", "data:text/html,x",
])
def test_start_url_refuses_non_links(raw):
    # A bare word would become a SEARCH in the address bar; a link pane only
    # ever opens the link it was given.
    assert bs._web_start_url(raw) is None


def test_platform_info_for_web_is_not_a_platform():
    info = bs._platform_info(None, bs.WEB_PLATFORM, "https://example.com/x")
    assert info["login_url"] == "https://example.com/x"
    assert info["label"] == "example.com"
    assert bs.WEB_PLATFORM not in bs._social_browser().PLATFORMS


class _Req:
    def __init__(self, email):
        self.session = {"user": {"email": email}} if email else {}


def _status(task, email):
    r = asyncio.run(bs.browser_pane_status(_Req(email), task))
    import json
    return r.status_code, json.loads(r.body)


def test_pane_status_is_scoped_to_its_requester():
    bs._PANES.clear()
    bs._note_pane(3922, "owner@example.com", live=True,
                  url="https://example.com/", runtime="desktop", device="mac")
    code, body = _status(3922, "owner@example.com")
    assert code == 200 and body["open"] is True
    assert body["url"] == "https://example.com/" and body["runtime"] == "desktop"
    assert "requester" not in body
    # Somebody else asking about the same task sees nothing at all.
    code, body = _status(3922, "other@example.com")
    assert body == {"ok": True, "open": False}
    code, _ = _status(3922, None)
    assert code == 401


def test_pane_tracks_navigation_and_close():
    bs._PANES.clear()
    bs._note_pane(7, "a@example.com", live=True, url="https://a.example/")
    bs._note_pane(7, "a@example.com", url="https://a.example/next")
    assert _status(7, "a@example.com")[1]["url"] == "https://a.example/next"
    bs._note_pane(7, "a@example.com", live=False)
    assert _status(7, "a@example.com")[1]["open"] is False


def test_no_task_no_registry():
    bs._PANES.clear()
    bs._note_pane(None, "a@example.com", live=True, url="https://x.example/")
    assert bs._PANES == {}


# --- a turn adopting the pane's tab (social_browser.adopt_pane) ---------------

class _Page:
    def __init__(self, url):
        self.url = url


class _Ctx:
    def __init__(self, *urls):
        self.pages = [_Page(u) for u in urls]


class _Sess:
    def __init__(self, *contexts):
        self.browser = type("B", (), {"contexts": list(contexts)})()
        self.context = contexts[0]
        self.watched = []

    def watch(self, page):
        self.watched.append(page)
        return page


def _sb(monkeypatch, status, sess):
    from neo.domain import social_browser as sb
    monkeypatch.setattr(sb, "pane_status", lambda n, **k: status)
    opened, closed = [], []

    def _open(pw, **kw):
        opened.append(kw)
        return sess
    monkeypatch.setattr(sb, "open_bridge", _open)
    monkeypatch.setattr(sb, "close_bridge", lambda s, page=None: closed.append(s))
    return sb, opened, closed


def test_adopt_pane_returns_the_exact_tab_and_watches_it(monkeypatch):
    sess = _Sess(_Ctx("https://a.example/", "https://b.example/x"))
    sb, opened, _ = _sb(monkeypatch, {"open": True, "runtime": "desktop",
                                      "url": "https://b.example/x",
                                      "device_id": "dev-1"}, sess)
    got = sb.adopt_pane(object(), requester="r@example.com", task_number=7)
    assert got is not None and got[1].url == "https://b.example/x"
    assert sess.watched == [got[1]], "an adopted tab must be watched to record"
    assert opened[0]["device_id"] == "dev-1", "pinned to the pane's own device"


def test_adopt_pane_never_guesses_a_same_site_tab(monkeypatch):
    sess = _Sess(_Ctx("https://b.example/other"))
    sb, _, closed = _sb(monkeypatch, {"open": True, "runtime": "desktop",
                                      "url": "https://b.example/x"}, sess)
    assert sb.adopt_pane(object(), requester="r@example.com", task_number=7) is None
    assert closed == [sess] and sess.watched == []


def test_adopt_pane_skips_a_server_pane_or_a_closed_one(monkeypatch):
    for st in ({"open": False}, {"open": True, "runtime": "server",
                                 "url": "https://b.example/x"}):
        sb, opened, _ = _sb(monkeypatch, st, _Sess(_Ctx("https://b.example/x")))
        assert sb.adopt_pane(object(), requester="r@example.com", task_number=7) is None
        assert opened == [], "no bridge connection when there is nothing to adopt"


# --- a turn driving the pane, whatever the runtime --------------

class _ActReq(_Req):
    def __init__(self, email, body):
        super().__init__(email)
        self._body = body

    async def json(self):
        return self._body


def _act(task, email, body):
    import json
    r = asyncio.run(bs.browser_pane_act(_ActReq(email, body), task))
    return r.status_code, json.loads(r.body)


def test_pane_act_reaches_a_server_runtime_pane_for_its_requester_only():
    bs._PANES.clear()
    bs._PANE_DRIVERS.clear()
    calls = []

    async def act(body):
        calls.append(body)
        return 200, {"ok": True, "url": "https://example.com/"}

    bs._note_pane(3894, "owner@example.com", live=True, url="https://example.com/",
                  runtime="server")
    bs._PANE_DRIVERS[3894] = {"requester": "owner@example.com", "act": act, "ws": None}
    code, body = _status(3894, "owner@example.com")
    assert body["drivable"] is True and body["runtime"] == "server"
    assert _act(3894, "owner@example.com", {"action": "read"})[0] == 200
    assert calls == [{"action": "read"}]
    # Someone else — even signed in — never reaches this pane.
    assert _act(3894, "other@example.com", {"action": "read"})[0] == 404
    assert _act(3894, None, {"action": "read"})[0] == 401
    assert _act(1, "owner@example.com", {"action": "read"})[0] == 404
    assert len(calls) == 1
    bs._PANE_DRIVERS.clear()


# --- vault_fill / vault_otp: fill from the requester's OWN vault ------------
# (Avery: a turn had to reveal + type, so the plaintext transited
# its Python process. These steps fill server-side and answer booleans only.)

_PW = "hunter2-S3CRET-pw"
_USER = "owner@example.com"


class _FakeVault:
    def __init__(self):
        self.entries = {
            # Both pinned to the _FillPage's site: a vault step fills only on
            # the entry's own site.
            "78": {"id": "78", "kind": "login", "owner": "owner@example.com",
                   "username": _USER, "password": _PW,
                   "totp_secret": "JBSWY3DPEHPK3PXP",
                   "url": "https://login.example.com/"},
            "99": {"id": "99", "kind": "login", "owner": "other@example.com",
                   "username": "o@example.com", "password": "other-secret",
                   "url": "https://login.example.com/"},
        }
        self.revealed = []
        self.code = "493817"

    def is_provisioned(self):
        return True

    def get_entry_safe(self, eid):
        e = self.entries.get(str(eid))
        if not e:
            return None
        return {"id": e["id"], "kind": e["kind"], "owner": e["owner"],
                "has_totp": bool(e.get("totp_secret")),
                "url": e.get("url", ""), "urls": list(e.get("urls") or [])}

    def owned_by(self, e, owner, owner_is_primary=False):
        return (e.get("owner") or "") == (owner or "")

    def reveal(self, eid):
        self.revealed.append(eid)
        return dict(self.entries[str(eid)])

    def totp_now(self, eid):
        self.revealed.append(eid)
        return self.code


class _Store:
    def __init__(self, role="owner"):
        self.role = role

    def get_user(self, email):
        return {"email": email, "role": self.role}


class _VActReq(_ActReq):
    def __init__(self, email, body, role="owner"):
        super().__init__(email, body)
        self.app = type("A", (), {})()
        self.app.state = type("S", (), {"store": _Store(role)})()


class _FillPage:
    """A page whose frames record what got typed into which field."""
    url = "https://login.example.com/"

    def __init__(self):
        self.typed = {}
        self.main_frame = self
        self.frames = [self]

    async def evaluate(self, js, arg=None):
        from neo.web import vault_signin as vs
        if js == vs._OTP_FILL_JS:
            self.typed["otp"] = arg
            return True
        if js == vs._CLEAR_MARKS_JS:
            return None
        return None

    async def title(self):
        return "Sign in"


@pytest.fixture
def fake_vault(monkeypatch):
    from neo.web.routes import vault as vr
    v = _FakeVault()
    monkeypatch.setattr(vr, "_vault_module", lambda: v)
    monkeypatch.setattr(vr, "_is_primary", lambda e: False)

    async def fake_fill(page, cdp, kind, text):
        page.typed[kind] = text
        return True
    monkeypatch.setattr(bs, "_autofill_field", fake_fill)
    return v


def _driver_running_the_real_step(page):
    """A pane driver that does what the session closure does for vault_*:
    hand the server-set entry to _pane_vault_step, then add url/title."""
    seen = []

    async def act(body):
        seen.append(dict(body))
        out = await bs._pane_vault_step(lambda: page, lambda: None, body["action"],
                                        str(body.get("_vault_entry") or ""), body)
        out["url"], out["title"] = page.url, await page.title()
        return (200 if out.get("ok") else 422), out
    return act, seen


def _vact(task, email, body, role="owner"):
    import json
    r = asyncio.run(bs.browser_pane_act(_VActReq(email, body, role), task))
    raw = r.body.decode()
    return r.status_code, json.loads(raw), raw


def _arm(page):
    bs._PANE_DRIVERS.clear()
    act, seen = _driver_running_the_real_step(page)
    bs._PANE_DRIVERS[3894] = {"requester": "owner@example.com", "act": act, "ws": None}
    return seen


def test_vault_fill_fills_own_entry_and_never_returns_the_secret(fake_vault):
    page = _FillPage()
    _arm(page)
    code, body, raw = _vact(3894, "owner@example.com",
                            {"action": "vault_fill", "entry_id": "78"})
    assert code == 200 and body["ok"] is True
    assert body["filled_username"] is True and body["filled_password"] is True
    assert page.typed == {"username": _USER, "password": _PW}
    assert _PW not in raw and "hunter2" not in raw
    assert set(body) <= {"ok", "filled_username", "filled_password", "filled_otp",
                         "url", "title", "error", "stages"}
    bs._PANE_DRIVERS.clear()


def test_vault_fill_one_field(fake_vault):
    page = _FillPage()
    _arm(page)
    code, body, _ = _vact(3894, "owner@example.com",
                          {"action": "vault_fill", "entry_id": "78", "field": "password"})
    assert code == 200 and page.typed == {"password": _PW}
    assert body["filled_username"] is False
    bs._PANE_DRIVERS.clear()


def test_vault_otp_fills_code_and_never_returns_it(fake_vault):
    page = _FillPage()
    _arm(page)
    code, body, raw = _vact(3894, "owner@example.com",
                            {"action": "vault_otp", "entry_id": "78"})
    assert code == 200 and body["filled_otp"] is True
    assert page.typed["otp"] == fake_vault.code
    assert fake_vault.code not in raw
    bs._PANE_DRIVERS.clear()


@pytest.mark.parametrize("entry", ["99", "nope", ""])
def test_vault_steps_refuse_a_foreign_or_guessed_entry(fake_vault, entry):
    page = _FillPage()
    seen = _arm(page)
    for action in ("vault_fill", "vault_otp", "vault_signin"):
        code, body, raw = _vact(3894, "owner@example.com",
                                {"action": action, "entry_id": entry})
        assert code == 404 and body["error"] == "no_entry"
        assert "other-secret" not in raw
    assert seen == [] and fake_vault.revealed == [] and page.typed == {}
    bs._PANE_DRIVERS.clear()


def test_vault_entry_cannot_be_smuggled_by_the_caller(fake_vault):
    # "_vault_entry" is server-set; a body naming someone else's entry there
    # (with a harmless entry_id of its own) must not reach the step.
    page = _FillPage()
    seen = _arm(page)
    code, _, raw = _vact(3894, "owner@example.com",
                         {"action": "vault_fill", "entry_id": "78", "_vault_entry": "99"})
    assert seen[0]["_vault_entry"] == "78"
    assert "other-secret" not in raw and page.typed.get("password") == _PW
    bs._PANE_DRIVERS.clear()


def test_guests_get_no_vault_steps(fake_vault):
    page = _FillPage()
    seen = _arm(page)
    code, body, _ = _vact(3894, "owner@example.com",
                          {"action": "vault_fill", "entry_id": "78"}, role="guest")
    assert code == 403 and body["error"] == "guest_no_vault"
    assert seen == [] and fake_vault.revealed == []
    bs._PANE_DRIVERS.clear()


class _WS:
    def __init__(self):
        self.sent = []

    async def send_text(self, t):
        self.sent.append(t)


def test_human_driving_gate_blocks_until_neo_has_the_wheel():
    holder, ws, evt = {"control": "you"}, _WS(), asyncio.Event()
    got = asyncio.run(bs._await_neo_control(
        holder, ws, evt, {"action": "vault_fill", "why": "sign you in"}))
    assert got is not None and got[0] == 409 and got[1]["error"] == "human_driving"
    assert '"control_request"' in ws.sent[0], "the pane asks the human"
    holder["control"] = "neo"
    assert asyncio.run(bs._await_neo_control(holder, ws, evt, {})) is None


def test_vault_step_runs_behind_the_wheel_gate():
    # The session's _pane_act must consult the gate BEFORE any vault step can
    # read plaintext: the gate call precedes the dispatch in the closure.
    src = pathlib.Path(bs.__file__).read_text()
    body = src[src.index("async def _pane_act("):]
    body = body[:body.index("async def _attach(")]
    assert body.index("_await_neo_control(") < body.index("_pane_vault_step(")
    assert "return refused" in body
