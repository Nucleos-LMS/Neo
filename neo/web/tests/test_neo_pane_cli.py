"""``neo pane`` + the foreground budget's pane exemption.

A single pane step from the chat turn goes through past the 60s cap and is
clamped to 45s; a browser SEQUENCE (``run`` / ``pilot``) is always a
background job. The CLI never prints image bytes or anything secret-shaped.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_spec = importlib.util.spec_from_file_location("neo_pane_under_test",
                                               _REPO_ROOT / "tools" / "neo_pane.py")
neo_pane = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(neo_pane)

from neo.core import foreground_budget as fb  # noqa: E402
from neo.core import job_credential as jc  # noqa: E402


# --------------------------------------------------------------- budget

@pytest.mark.parametrize("cmd,kind", [
    ("neo pane status", fb.PANE),
    ("neo pane read --task 2786", fb.PANE),
    ("neo pane screenshot --out /tmp/x.jpg", fb.PANE),
    ("neo pane click --text 'Update card'", fb.PANE),
    ("neo pane vault-card-fill abc123", fb.PANE),
    ("neo pane run swap.py", fb.HANDOFF),
    ("neo pane pilot 'swap the card'", fb.HANDOFF),
])
def test_pane_commands_classify(cmd, kind):
    assert fb.classify("Bash", {"command": cmd}) == kind


def test_pane_help_and_chained_commands_are_not_exempt():
    assert fb.classify("Bash", {"command": "neo pane --help"}) != fb.PANE
    assert fb.classify("Bash", {"command": "neo pane read; sleep 300"}) != fb.PANE


def test_a_pane_step_is_allowed_past_the_cap_and_clamped_to_45s():
    t = [0.0]
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=lambda: t[0])
    assert b.check("Bash", {"command": "ls"}) is None      # starts the clock
    t[0] = 500.0
    assert b.check("Bash", {"command": "ls"})              # WORK refused past the cap
    step = {"command": "neo pane read", "timeout": 600_000}
    assert b.check("Bash", step) is None                   # a pane step is not
    assert b.clamp_timeout_s("Bash", step) == fb.PANE_STEP_MAX_S
    assert b.check("Bash", {"command": "neo pane run swap.py"}) is None
    assert b.clamp_timeout_s("Bash", {"command": "neo pane run swap.py",
                                      "timeout": 600_000}) is None  # handoff: never cut
    # clamped even before the budget's clock starts, and never RAISED
    fresh = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=lambda: 0.0)
    assert fresh.clamp_timeout_s("Bash", {"command": "neo pane read"}) == fb.PANE_STEP_MAX_S
    assert fresh.clamp_timeout_s("Bash", {"command": "neo pane read", "timeout": 10_000}) is None
    assert fb.PANE_STEP_MAX_S == 45.0


# ------------------------------------------------------------------ CLI

def test_clamp_step_keeps_one_step_under_the_shell_cap():
    assert neo_pane.clamp_step(None, 0) == (neo_pane.STEP_DEFAULT_S, 0.0)
    t, w = neo_pane.clamp_step(500, 500)
    assert w == neo_pane.WAIT_MAX_S and t + w <= neo_pane.STEP_MAX_S
    assert neo_pane.STEP_MAX_S < fb.PANE_STEP_MAX_S
    assert neo_pane.clamp_step(1, 0)[0] == 5.0


def test_scrub_drops_image_bytes_and_secretish_keys():
    out = neo_pane.scrub({"ok": True, "jpeg_b64": "AAAA", "password": "p", "card_number": "4",
                          "nested": [{"otp_code": "1", "cvv": "2", "url": "u"}],
                          "filled_password": True, "token": "t", "text": "page"})
    assert out == {"ok": True, "nested": [{"url": "u"}], "filled_password": True, "text": "page"}


def test_default_task_from_env_then_the_job_credential(monkeypatch):
    monkeypatch.setenv("NEO_TASK_NUMBER", "77")
    assert neo_pane.default_task() == 77
    monkeypatch.delenv("NEO_TASK_NUMBER")
    monkeypatch.delenv("ECHO_TASK_NUMBER", raising=False)
    monkeypatch.setenv("NEO_JOB_TOKEN", jc.mint(2786, "a@x.com", "j", secret=b"s" * 32)["token"])
    assert neo_pane.default_task() == 2786
    monkeypatch.delenv("NEO_JOB_TOKEN")
    assert neo_pane.default_task() is None


class _FakeSB:
    def __init__(self):
        self.calls = []

    def pane_act(self, task, action, **kw):
        self.calls.append(("act", task, action, kw))
        if action == "screenshot":
            return {"ok": True, "jpeg_b64": base64.b64encode(b"\xff\xd8jpeg").decode()}
        return {"ok": True, "action": action}

    def pane_status(self, task, **kw):
        self.calls.append(("status", task, kw))
        return {"open": True}

    def pane_pilot(self, task, goal, **kw):
        self.calls.append(("pilot", task, goal, kw))
        return {"ok": True, "run_id": "r1"}

    def _pane_call(self, method, path, **kw):
        self.calls.append(("call", method, path))
        return {"entries": [{"id": "e1", "label": "Sample card", "kind": "card", "last4": "0000",
                             "card_number": "SHOULD-NOT-SHOW", "password": "nope"}]}


@pytest.fixture
def sb(monkeypatch):
    f = _FakeSB()
    monkeypatch.setattr(neo_pane, "_sb", lambda: f)
    monkeypatch.setenv("NEO_TASK_NUMBER", "2786")
    return f


def test_screenshot_writes_a_file_and_prints_no_bytes(sb, tmp_path, capsys):
    out = tmp_path / "shot.jpg"
    assert neo_pane.main(["screenshot", "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert out.read_bytes() == b"\xff\xd8jpeg"
    assert printed["screenshot"] == str(out) and "jpeg_b64" not in printed


def test_steps_are_clamped_and_routed(sb, capsys):
    assert neo_pane.main(["click", "--text", "Update card", "--timeout", "999",
                          "--wait-for-control", "60", "--why", "card swap"]) == 0
    _, task, action, kw = sb.calls[-1]
    assert (task, action, kw["text"]) == (2786, "click", "Update card")
    assert kw["wait_for_control"] == neo_pane.WAIT_MAX_S
    assert kw["timeout"] + kw["wait_for_control"] <= neo_pane.STEP_MAX_S
    assert neo_pane.main(["vault-card-fill", "e1"]) == 0
    assert sb.calls[-1][2:4] == ("vault_card_fill", {"entry_id": "e1", "timeout": 30.0})


def test_vault_list_is_redacted(sb, capsys):
    assert neo_pane.main(["vault-list"]) == 0
    text = capsys.readouterr().out
    assert "SHOULD-NOT-SHOW" not in text and "nope" not in text
    assert json.loads(text)["entries"] == [{"id": "e1", "label": "Sample card", "kind": "card",
                                            "last4": "0000"}]


def test_pilot_is_always_background(sb, capsys):
    assert neo_pane.main(["pilot", "swap the card", "--vault-entry", "e1"]) == 0
    kind, task, goal, kw = sb.calls[-1]
    assert kind == "pilot" and kw["background"] is True and kw["timeout"] <= 30


def test_run_builds_a_detach_launch(tmp_path, monkeypatch):
    script = tmp_path / "swap.py"
    script.write_text("print(1)\n")
    a = neo_pane.parser().parse_args(["run", "--name", "swap-1", "--no-vault",
                                      str(script), "--vendor", "readai"])
    argv = neo_pane.run_argv(a)
    i = argv.index("launch")
    assert argv[i + 1] == "swap-1" and "--no-vault" in argv
    assert argv[argv.index("--") + 2:] == [str(script.resolve()), "--vendor", "readai"]
    assert argv[1].endswith("tools/detach.py")
    a = neo_pane.parser().parse_args(["run", str(script)])
    assert "--no-vault" not in neo_pane.run_argv(a)  # vault access by default


def test_no_task_is_a_clear_error(monkeypatch, capsys):
    for k in ("NEO_TASK_NUMBER", "ECHO_TASK_NUMBER", "NEO_JOB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert neo_pane.main(["status"]) == 2
    assert "no task" in capsys.readouterr().out


def test_neo_cli_lists_pane():
    src = (_REPO_ROOT / "tools" / "neo_cli.py").read_text()
    import re
    assert re.search(r'"pane":\s*\("tools/neo_pane.py"', src)


# --------------------------------------------------------------- scroll
# On some hosted billing pages keys do not scroll
# the inner container, so the Card field was unreachable. `scroll` sends a
# real mouse wheel at a point, which scrolls whatever sits under it.

def test_scroll_cli_flags_and_kv_form(sb, capsys):
    assert neo_pane.main(["scroll"]) == 0
    assert sb.calls[-1][2] == "scroll"
    assert {k: sb.calls[-1][3].get(k) for k in ("nx", "ny", "dy")} == \
        {"nx": None, "ny": None, "dy": None}  # server defaults apply
    assert neo_pane.main(["scroll", "--tab", "T1", "nx=0.3", "ny=0.7", "dy=-400"]) == 0
    kw = sb.calls[-1][3]
    assert (kw["tab"], float(kw["nx"]), float(kw["ny"]), kw["dy"]) == ("T1", 0.3, 0.7, -400)
    assert neo_pane.main(["scroll", "--dy", "1200", "dx=50"]) == 0
    kw = sb.calls[-1][3]
    assert (kw["dy"], kw["dx"]) == (1200.0, 50)
    assert neo_pane.main(["act", "scroll", "dy=900"]) == 0
    assert sb.calls[-1][2:4][0] == "scroll" and sb.calls[-1][3]["dy"] == 900


def test_scroll_is_a_quick_pane_step():
    assert fb.classify("Bash", {"command": "neo pane scroll dy=800"}) == fb.PANE


def test_scroll_server_side_dispatches_a_mouse_wheel():
    import asyncio
    from neo.web.routes import browser_session as bs

    assert "scroll" in bs._PANE_ACTIONS
    assert bs._scroll_msg({}) == {"t": "wheel", "nx": 0.5, "ny": 0.5, "dx": 0.0, "dy": 800.0}
    # CLI k=v values may arrive as strings; garbage falls back, extremes clamp.
    m = bs._scroll_msg({"nx": "0.25", "ny": 3, "dy": "-99999", "dx": "junk"})
    assert m == {"t": "wheel", "nx": 0.25, "ny": 1.0, "dx": 0.0, "dy": -20000.0}

    sent = []

    class _CDP:
        async def send(self, method, params):
            sent.append((method, params))

    asyncio.run(bs._dispatch_input(_CDP(), bs._scroll_msg({"ny": 0.8, "dy": 600}), 1000, 500))
    assert sent == [("Input.dispatchMouseEvent", {
        "type": "mouseWheel", "x": 500.0, "y": 400.0, "deltaX": 0.0, "deltaY": 600.0})]


def test_the_scroll_step_is_wired_into_pane_step():
    import inspect
    from neo.web.routes import browser_session as bs
    src = inspect.getsource(bs)
    i = src.index("async def _pane_step(")
    body = src[i:src.index("unknown_action", i)]
    assert 'kind == "scroll"' in body and "_scroll_msg(action)" in body
