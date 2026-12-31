"""Disconnect ends the access at the service too, says so when it could not,
and the copy kept here is really deleted after 30 days."""
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections, integrations_registry as reg, public_http  # noqa: E402

SUPER, MEMBER, GUEST = "alex@example.com", "sam.member@example.com", "gil.guest@example.com"


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(connections, "_primary", lambda: SUPER)
    return d


@pytest.fixture
def vendor(monkeypatch):
    """The stand-in service. ``answer`` is what it says; ``calls`` what it got."""
    class V:
        calls, answer = [], (200, b"{}")
    v = V()
    v.calls = []

    def request(method, url, headers, body=None, *, timeout=20):
        v.calls.append((method, url, {k.lower(): x for k, x in headers.items()}, (body or b"").decode()))
        if isinstance(v.answer, Exception):
            raise v.answer
        return v.answer(v.calls[-1]) if callable(v.answer) else v.answer
    monkeypatch.setattr(public_http, "request", request)
    return v


def _save(creds, slug, blob, who=None):
    base = creds if who is None else creds / "users" / who
    base.mkdir(parents=True, exist_ok=True)
    f = base / reg.get_integration(slug).token_file
    f.write_text(json.dumps(blob))
    return f


def _off(slug, who=SUPER):
    row = reg.get_integration(slug)
    out = reg.disconnect(row, user=who)
    return reg.disconnect_answer(row, out), out


TOKENS = {"access_token": "at-1", "refresh_token": "rt-1", "client_id": "cid", "client_secret": "sec"}


@pytest.mark.parametrize("slug,extra,host,sent", [
    ("google_primary", {}, "oauth2.googleapis.com", "rt-1"),
    ("readai", {}, "authn.read.ai", "rt-1"),
    ("salesforce", {"instance_url": "https://acme.my.salesforce.com"}, "acme.my.salesforce.com", "rt-1"),
    ("notion", {}, "api.notion.com", "at-1"),
])
def test_the_service_is_asked_to_end_it(creds, vendor, slug, extra, host, sent):
    f = _save(creds, slug, {**TOKENS, **extra})
    said, _ = _off(slug)
    assert not f.exists() and said["level"] == "ok" and said["link"] is None
    assert "has ended" in said["message"]
    (method, url, _h, body), = vendor.calls
    assert method == "POST" and urllib.parse.urlsplit(url).hostname == host
    assert "revoke" in url and sent in body and sent not in url


def test_slack_ends_the_persons_token_not_the_bot(creds, vendor):
    vendor.answer = (200, b'{"ok": true, "revoked": true}')
    _save(creds, "slack", {"access_token": "xoxp-mine", "bot_token": "xoxb-bot"}, MEMBER)
    said, _ = _off("slack", MEMBER)
    assert said["level"] == "ok"
    (_m, _u, headers, body), = vendor.calls
    assert headers["authorization"] == "Bearer xoxp-mine" and "xoxb" not in body + str(headers)
    # 200 with a no inside is a no.
    vendor.answer = (200, b'{"ok": false, "error": "ratelimited"}')
    _save(creds, "slack", {"access_token": "xoxp-mine"}, MEMBER)
    assert _off("slack", MEMBER)[0]["level"] == "err"


@pytest.mark.parametrize("answer", [(500, b"oops"), OSError("no route"), (400, b'{"error": "invalid_client"}')])
def test_a_failure_is_shown_with_where_to_finish(creds, vendor, answer):
    vendor.answer = answer
    f = _save(creds, "google_primary", TOKENS)
    said, _ = _off("google_primary")
    assert not f.exists()                       # Neo's own half is done all the same
    assert said["level"] == "err" and "did not confirm" in said["message"]
    assert said["link"].startswith("https://myaccount.google.com/")
    assert "rt-1" not in str(said) and "at-1" not in str(said)


def test_a_token_that_was_over_already_is_no_failure(creds, vendor):
    vendor.answer = (400, b'{"error": "invalid_token"}')
    _save(creds, "google_primary", TOKENS)
    assert _off("google_primary")[0]["level"] == "ok" and len(vendor.calls) == 2


def test_another_connection_with_the_same_account_keeps_working(creds, vendor):
    _save(creds, "google_primary", {**TOKENS, "account": SUPER})
    other = _save(creds, "google_youtube", {**TOKENS, "refresh_token": "rt-2", "access_token": "at-2", "account": SUPER})
    said, _ = _off("google_primary")
    assert vendor.calls == [] and other.exists() and "was not cancelled" in said["message"]
    # Somebody else's account at the same service is no reason to keep it.
    other.write_text(json.dumps({**TOKENS, "refresh_token": "rt-2", "access_token": "at-2", "account": MEMBER}))
    _save(creds, "google_primary", {**TOKENS, "account": SUPER})
    assert _off("google_primary")[0]["level"] == "ok" and len(vendor.calls) == 1


def test_an_address_in_the_file_cannot_take_the_token_elsewhere_in_clear(creds, vendor):
    _save(creds, "salesforce", {**TOKENS, "instance_url": "http://acme.my.salesforce.com"})
    assert _off("salesforce")[0]["level"] == "err" and vendor.calls == []


def test_a_key_says_it_still_works_at_the_service(creds, vendor):
    _save(creds, "clickup", {"api_key": "k", "access_token": "k"})
    said, _ = _off("clickup")
    assert "until you delete it there" in said["message"] and said["link"] and vendor.calls == []


def test_github_is_uninstalled(creds, vendor, monkeypatch):
    from neo.domain import github_app
    monkeypatch.setattr(github_app, "mint_app_jwt", lambda cfg=None: "app-jwt")
    vendor.answer = (204, b"")
    _save(creds, "github", {"installation_id": 77})
    assert _off("github")[0]["level"] == "ok"
    assert vendor.calls[0][:2] == ("DELETE", "https://api.github.com/app/installations/77")


def test_the_page_says_it_before_and_salesforce_has_the_button(creds, vendor):
    row = reg.get_integration("salesforce")
    assert "disconnect" in row.actions
    assert reg.status_for(row, SUPER)["disconnect_note"] is None
    _save(creds, "salesforce", {**TOKENS, "instance_url": "https://acme.my.salesforce.com"})
    note = reg.status_for(row, SUPER)["disconnect_note"]
    assert "30 days" in note and "asks Salesforce to end its access" in note


def test_nothing_there_asks_nobody(creds, vendor):
    said, _ = _off("google_primary")
    assert "already disconnected" in said["message"] and vendor.calls == []


def test_kept_copies_go_after_thirty_days(creds, vendor):
    f = _save(creds, "google_primary", TOKENS)
    _, out = _off("google_primary")
    kept = Path(out["moved"][0])
    folder = kept.parent / "a-folder"
    folder.mkdir()
    now = time.time()
    assert reg.purge_disconnected(now + 29 * 86400) == 0 and kept.exists()
    assert reg.purge_disconnected(now + 31 * 86400) >= 1 and not kept.exists()
    assert folder.is_dir() and not f.exists()


def test_the_hourly_sweep_runs_it():
    src = (Path(__file__).parents[1] / "app.py").read_text()
    assert src.index("purge_disconnected") < src.index("task_lifecycle.purge_expired, app.state.store")


@pytest.mark.parametrize("bad,why", [
    ({"url": "https://evil.example/x"}, "same host"), ({"url": "http://x.example/r"}, "revoke.url"),
    ({}, "needs a url"), ({"url": "https://x.example/r", "headers": {"Authorization": "x"}}, "headers"),
    ({"url": "https://x.example/r", "fn": "os.system"}, "unknown keys")])
def test_a_record_cannot_send_the_token_elsewhere(bad, why):
    from neo.core import vendor_revoke
    assert any(why in p for p in vendor_revoke.problems(bad, "https://x.example/t"))
    assert vendor_revoke.problems({"url": "https://x.example/r"}, "https://x.example/t") == []


# --- the organization's Buffer key asks the sharing rule --------------------------

@pytest.fixture
def buffer_key(creds, monkeypatch):
    from neo.domain import buffer
    f = creds / "buffer_token.json"
    f.write_text('{"api_key": "invented-buffer-key"}')
    monkeypatch.setattr(buffer, "TOKEN_FILE", f)
    monkeypatch.setattr(connections, "_user_role", lambda e: {SUPER: "super_admin", MEMBER: "member"}.get(e, "guest"))
    monkeypatch.setattr(connections, "_known_principal", lambda e: True)
    rule = {"policy": "approve"}
    monkeypatch.setattr(connections, "_sharing_policy", lambda app: rule["policy"])
    monkeypatch.setattr(connections, "shared_use_approved", lambda who, app: rule.get("yes", False))
    return rule


def test_buffer_waits_for_the_owners_yes(buffer_key):
    from neo.domain import buffer
    with pytest.raises(buffer.BufferDisabled, match="owner's yes"):
        buffer.BufferConfig.load(MEMBER)
    assert buffer.BufferConfig.load(SUPER).api_key == "invented-buffer-key"
    with pytest.raises(buffer.BufferDisabled, match="saying who"):
        buffer.BufferConfig.load()                  # nobody named is nobody allowed
    buffer_key["yes"] = True
    assert buffer.BufferConfig.load(MEMBER).api_key == "invented-buffer-key"
    with pytest.raises(buffer.BufferDisabled):
        buffer.BufferConfig.load(GUEST)


def test_a_post_that_stays_queued_is_not_called_cancelled(buffer_key, monkeypatch):
    from neo.domain import buffer
    from neo.web.routes import tasks

    class Base:
        saved = None

        def update_vulcan_draft(self, tn, did, draft_meta_json):
            self.saved = json.loads(draft_meta_json)

        def get_vulcan_draft(self, tn, did):
            return {"draft_meta_json": json.dumps(self.saved)} if self.saved else None
    base = Base()
    no = tasks._take_planned_off(base, 1, "d", {"buffer_scheduled": True, "buffer_post_ids": ["p1"]}, MEMBER)
    assert no["error"] == "old_post_still_planned" and "owner's yes" in no["detail"]
    assert base.saved["buffer_scheduled"] and base.saved["buffer_post_ids"] == ["p1"]
    monkeypatch.setattr(buffer, "delete_post", lambda pid, user=None: {"id": pid})
    assert tasks._take_planned_off(base, 1, "d", {"buffer_scheduled": True, "buffer_post_ids": ["p1"]}, MEMBER) is None
    assert base.saved == {}
