"""`tools/app_run.py --grant` honors the human-tap rule.

POST /api/org/apps/<slug>/permissions answers a turn token with 403
(human_tap_only). The CLI wrote the same grant straight into the database, so
a turn could take the CLI instead. From a turn it now refuses; an operator
shell keeps the documented `--grant <permission> --as <owner>` path."""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

OWNER = "harp@example.com"
SLUG = "acme_expense"

_MARKERS = [p + b for b in ("TURN_TOKEN", "TASK_NUMBER", "REQUESTER", "SESSION_WORKER",
                            "TURN_STORE_URL", "JOB_TOKEN", "TURN_ACCEPTED_AT")
            for p in ("NEO_", "ECHO_")]


def _load_app_run():
    spec = importlib.util.spec_from_file_location(
        "app_run_under_test", _REPO / "tools" / "app_run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def world(tmp_path, monkeypatch):
    for k in _MARKERS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    monkeypatch.setattr(org_apps, "_is_super", lambda e: False)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e == OWNER)
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "member")
    org_apps.add_app({"slug": SLUG, "display_name": "Acme", "kind": "browser_session",
                      "identity_mode": "personal",
                      "login_url": "https://app.acme-expense.com/login"},
                     created_by=OWNER)
    org_apps.update_app(SLUG, {"permissions": ["device_browser", "files"]}, actor=OWNER)
    return org_apps


def _grant(cli, perm="device_browser"):
    return cli.main([SLUG, "--grant", perm, "--as", OWNER])


@pytest.mark.parametrize("marker", ["NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "NEO_TASK_NUMBER",
                                    "NEO_JOB_TOKEN", "NEO_REQUESTER"])
def test_a_turn_cannot_grant_through_the_cli(world, monkeypatch, capsys, marker):
    monkeypatch.setenv(marker, "x")
    cli = _load_app_run()
    assert _grant(cli) == 3
    err = capsys.readouterr().err
    assert "REFUSED" in err and marker in err
    assert f"/app/apps/{SLUG}/settings" in err          # where the human taps
    assert "human_tap_only" in err
    assert world.has_permission(SLUG, "device_browser") is False
    assert world.granted_permissions(SLUG) == set()


def test_a_grant_from_a_turn_is_refused_before_anything_else_happens(world, monkeypatch, capsys):
    from neo.core import devices as dv
    monkeypatch.setattr(dv, "find_device", lambda who, ref: {"device_id": "dev-1"})
    monkeypatch.setattr(dv, "visible_devices", lambda *a, **k: [])
    monkeypatch.setenv("NEO_TURN_TOKEN", "x")
    cli = _load_app_run()
    assert cli.main([SLUG, "--set-device", "Desk Mac", "--grant", "files", "--as", OWNER]) == 3
    assert "human_tap_only" in capsys.readouterr().err
    assert not (world.get_spec(SLUG) or {}).get("device")


def test_an_operator_shell_still_grants(world, capsys):
    cli = _load_app_run()
    assert cli.turn_context() is None
    assert _grant(cli) == 0
    assert world.has_permission(SLUG, "device_browser") is True
    out = capsys.readouterr().out
    assert '"device_browser"' in out


def test_an_operator_grant_still_obeys_ownership(world, capsys):
    cli = _load_app_run()
    assert cli.main([SLUG, "--grant", "files", "--as", "stranger@example.com"]) == 3
    assert world.has_permission(SLUG, "files") is False


def test_a_blank_marker_is_not_a_turn(world, monkeypatch):
    # scrub_turn_env blanks keys rather than deleting them
    monkeypatch.setenv("NEO_TURN_TOKEN", "")
    monkeypatch.setenv("ECHO_TASK_NUMBER", "  ")
    cli = _load_app_run()
    assert cli.turn_context() is None


@pytest.fixture()
def in_turn(world, monkeypatch, tmp_path):
    """The CLI in a turn: it talks to the real service as that turn and may
    not open the database itself."""
    pytest.importorskip("authlib")
    from fastapi.testclient import TestClient
    from neo.core import devices as dv, service_send as S, turn_principal as tp
    for k, v in (("VULCAN_MULTI_USER", "1"), ("VULCAN_ALLOWED_EMAILS", OWNER), ("NEO_ALLOW_ANY_BRANCH", "1"),
                 ("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod"),
                 ("ECHO_PRIMARY_USER", "alex@example.com")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(S, "_ask", lambda store, q: None)
    import neo.web.app as web
    app = web.create_app()
    base = getattr(app.state.store, "_base", None) or app.state.store
    base.add_invited_user(OWNER, role="member")
    n, _ = base.get_or_create_task(
        thread_ts="web-1", session_uuid="u1", conversation_id=None, local_task_id="web-1",
        user_message="notes", now=1000, task_kind="dm_claude", owner_email=OWNER)
    monkeypatch.setattr(dv, "visible_devices", lambda *a, **k: [
        {"device_id": "dev-1", "label": "Desk Mac", "online": True, "bridge_ready": True,
         "owner_email": OWNER, "owned": False},
        {"device_id": "dev-2", "label": "Old Mac", "online": False,
         "owner_email": OWNER, "owned": False}])
    token = tp.mint(n, OWNER)
    monkeypatch.setenv("NEO_TURN_TOKEN", token)
    cli = _load_app_run()
    with TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 5)) as c:
        import os

        def host(method, path, body, timeout=120):
            os.environ.pop("NEO_TURN_TOKEN")           # the service is no turn
            try:
                kw = {} if body is None else {"content": body} if isinstance(body, bytes) else {"json": body}
                r = c.request(method, path, headers={tp.HEADER: token, "accept": "application/json"}, **kw)
                return r.json()
            finally:
                os.environ["NEO_TURN_TOKEN"] = token
        monkeypatch.setattr(cli, "_host", host)

        def no_db(name):
            def refuse(*a, **k):
                if os.environ.get("NEO_TURN_TOKEN"):
                    raise AssertionError(f"{name} opened the store in a turn")
                return real[name](*a, **k)
            return refuse
        real = {k: getattr(world, k) for k in ("get_spec", "revoke_permission", "update_app", "granted_permissions")}
        for k in real:
            monkeypatch.setattr(world, k, no_db(k))
        yield cli


def _out(cli, capsys, *args):
    code = cli.main([SLUG, *args, "--as", OWNER])
    got = capsys.readouterr()
    return code, got.out, got.err


def test_a_turn_may_still_revoke(world, in_turn, monkeypatch, capsys):
    import os
    with monkeypatch.context() as m:
        m.delenv("NEO_TURN_TOKEN")
        world.grant_permission(SLUG, "files", actor=OWNER)
        assert world.has_permission(SLUG, "files") is True
    code, out, err = _out(in_turn, capsys, "--revoke", "files")
    assert code == 0, err
    monkeypatch.delenv("NEO_TURN_TOKEN")
    assert "NEO_TURN_TOKEN" not in os.environ and world.has_permission(SLUG, "files") is False


def test_the_other_settings_go_through_the_service_too(world, in_turn, capsys):
    code, out, err = _out(in_turn, capsys, "--devices")
    assert code == 0 and "Desk Mac" in out and "ready" in out and "offline" in out, err
    code, out, err = _out(in_turn, capsys, "--set-device", "desk mac")
    assert code == 0 and "pinned to: dev-1" in out, err
    code, out, err = _out(in_turn, capsys, "--set-device", "none")
    assert code == 0 and "pinned to: (none" in out, err
    code, out, err = _out(in_turn, capsys, "--set-device", "somebody else's")
    assert code == 3 and "no device of yours" in err
    code, out, err = _out(in_turn, capsys, "--permissions")
    assert code == 0 and "device_browser" in out, err
    code, out, err = _out(in_turn, capsys, "--list-ui")
    assert code == 0 and "history:" in out, err


def test_a_change_that_waits_for_the_person_is_not_reported_as_done(in_turn, monkeypatch, capsys):
    monkeypatch.setattr(in_turn, "_host", lambda *a, **k: {
        "ok": False, "needs_yes": True, "id": "h1", "status": "pending", "detail": "asked"})
    monkeypatch.setattr(in_turn, "_wait", lambda out, s: out)
    code, out, err = _out(in_turn, capsys, "--revoke", "files")
    assert code == 4 and "null" not in out, (out, err)


def test_the_http_route_is_still_a_human_tap():
    # the CLI rule mirrors this one; if the route opens, revisit both
    from neo.web import turn_auth
    assert turn_auth.is_human_tap("POST", f"/api/org/apps/{SLUG}/permissions")
