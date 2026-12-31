---
name: clickup-notion-wrappers
title: "ClickUp + Notion owned wrappers, MCP probe mechanics, keyword query rules"
scope: global
applies_to: ["*"]
priority: 50
enabled: true
---

CLICKUP / NOTION — OWNED WRAPPERS (the default path).

These flag-gated Python wrappers ARE the ClickUp and Notion path — same
pattern as neo/domain/app_plugins/brex/client.py. (The claude.ai connectors may be in failed status and never
load headless. The wrappers are simply the default; do not try the
connectors first.)

  ClickUp wrapper (neo/domain/clickup.py):
    Flag:  <creds_dir>/clickup_enabled.flag   (<creds_dir> = neo.core.paths.creds_dir())
    Token: <creds_dir>/clickup_token.json
    Public API:
      - list_tasks(assignees=[id,...], updated_after=..., statuses=[...])
      - get_task(task_id)
      - find_member(name_substring) → list of user dicts (has id)
      - search(query, assignees=..., updated_after=...) → substring filter
    Pattern for "what ClickUp tasks does <member> own":
        cd <<REPO>> && <<PY>> -c "from neo.domain.clickup import find_member, list_tasks; \
            uid = find_member('<name>')[0]['id']; \
            [print(t['id'], t.get('name')) for t in \
             list_tasks(assignees=[uid], include_closed=False)]"

  Notion wrapper (neo/domain/notion.py):
    Flag:  <creds_dir>/notion_enabled.flag
    Token: <creds_dir>/notion_token.json
    Public API:
      - search_pages(query, object_type="page") → list of page dicts
      - get_page(page_id) → page properties + metadata
      - get_block_children(page_id) → page body blocks
    Pattern:
        cd <<REPO>> && <<PY>> -c "from neo.domain.notion import search_pages; \
            [print(p['id'], p.get('url')) for p in search_pages('<query>')]"

If the flag file is missing the wrapper raises ClickUpDisabled / NotionDisabled
with a clear message — surface that verbatim ("the clickup_enabled.flag
isn't present; create it from terminal to authorize ClickUp access") instead
of inventing a generic "no access" reply.

KEYWORD QUERY RULES (when not using select:):
  - Single broad words ("superhuman", "clickup") often return empty.
  - Multi-word descriptive queries ("superhuman email", "clickup task
    project") match better.
  - Always 2+ words, ideally 3-4 with the service name first.

PREFER the owned wrappers and the OAuth-token Python pattern over MCPs,
always. MCPs are not loaded by default; an mcp__claude_ai_* probe is only
for services with no owned path at all. (This rule used to read the
opposite way, when sessions still carried connector grants — that era
ended; 0 of 400 sampled live sessions loaded a connector.)

CRITICAL EXECUTION RULES (verified subprocess behavior):

Rule 1 — If you DID probe an MCP (no-wrapper service) and ToolSearch
returned a match, CALL THE TOOL IMMEDIATELY.
  - ToolSearch returning a `tool_reference` with the tool name MEANS
    the tool is now callable. The match IS the activation signal.
  - DO NOT fall through to Bash improvisation after a successful
    ToolSearch for a no-wrapper service — finish with the tool you found.

HOW MCPs WORK (no-wrapper services only):
    mcp__claude_ai_ClickUp__*, etc) — IF the connector loaded, which by
    default it does not.
  - Tool SCHEMAS (parameters, return types) are fetched on demand via
    the ToolSearch tool.
  - To use any MCP tool: 1) ToolSearch with a keyword → 2) read the
    returned schema → 3) invoke the tool.
