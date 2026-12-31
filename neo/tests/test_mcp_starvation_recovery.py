"""What ``RunResult.mcp_starved`` says: whether any connector tools came up. Since
turns start without connectors it is normal, and no reason to start over."""
from __future__ import annotations

import sys
from pathlib import Path
from neo.core.runner import RunResult, _process_line  # noqa: E402


def test_run_result_has_mcp_starved_field():
    """The new field must default to False so existing callers that
    construct RunResult() without it are unaffected."""
    r = RunResult()
    assert hasattr(r, "mcp_starved")
    assert r.mcp_starved is False


def test_process_line_flags_empty_mcp_servers_at_init():
    """system init with mcp_servers=[] must flip mcp_starved=True. This
    is the actual signal for the eca44480 failure mode."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"init",'
        '"session_id":"new-session-uuid",'
        '"tools":["Bash","ToolSearch","WebFetch"],'
        '"mcp_servers":[]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is True
    assert r.session_id == "new-session-uuid"


def test_process_line_flags_missing_mcp_servers_key():
    """If mcp_servers key is absent (older claude_code build, edge case),
    treat the same as empty — there are no MCPs available."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"init",'
        '"session_id":"abc",'
        '"tools":["Bash"]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is True


def test_process_line_does_not_flag_when_mcp_servers_populated():
    """Healthy session with at least one MCP server must NOT flip the
    flag (otherwise we'd loop on every spawn)."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"init",'
        '"session_id":"healthy",'
        '"tools":["Bash","mcp__claude_ai_Read_AI__list_meetings"],'
        '"mcp_servers":[{"name":"claude.ai Read.AI","status":"connected"}]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is False


def test_process_line_flags_connected_but_zero_mcp_tools():
    """The failure mode: servers handshake as 'connected' (non-empty
    mcp_servers) yet the init exposes ZERO mcp__ tools. The old all-or-nothing
    `not mcp_servers` check missed this and the heal never fired. The session
    is just as connector-blind as an empty-mcp_servers one, so flag it."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"init",'
        '"session_id":"connected-but-blind",'
        '"tools":["Bash","ToolSearch","WebFetch"],'
        '"mcp_servers":[{"name":"claude.ai Superhuman","status":"connected"}]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is True


def test_process_line_does_not_flag_when_tools_absent_but_servers_present():
    """Guard against false positives: when the init carries NO tools list at
    all (some builds omit it) but mcp_servers IS populated, we must fall back
    to the mcp_servers signal and NOT flag — otherwise every healthy resume
    would force a needless fresh retry."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"init",'
        '"session_id":"healthy-no-tools-key",'
        '"mcp_servers":[{"name":"claude.ai Gmail","status":"connected"}]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is False


def test_process_line_other_event_types_do_not_set_starved():
    """Only system/init events touch the flag. Assistant / tool_use /
    result events must leave it alone."""
    r = RunResult()
    for line in (
        '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}',
        '{"type":"result","result":"final answer"}',
        '{"type":"user","message":{"content":[]}}',
    ):
        _process_line(line, r)
    assert r.mcp_starved is False


def test_process_line_init_without_subtype_does_not_set():
    """System events with subtype other than 'init' must not flip the
    flag — only the FIRST init event reflects the registry state."""
    r = RunResult()
    line = (
        '{"type":"system","subtype":"some_other","mcp_servers":[]}'
    )
    _process_line(line, r)
    assert r.mcp_starved is False
