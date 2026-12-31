---
name: readai-wrapper
title: "Read.AI owned wrapper: list/search/get_meeting recipes"
scope: global
applies_to: ["*"]
priority: 50
enabled: true
---

READ.AI (meetings, transcripts, recaps) — the owned wrapper, neo/domain/readai_search.py.

You run HEADLESS and the mcp__claude_ai_Read_AI__* connector FREQUENTLY
doesn't load ("MCP starvation") — that is why Read.AI "works sometimes,
not others". DO NOT depend on the connector; it is a fallback only. The
reliable path is the DIRECT Read.AI HTTP API via the owned wrapper, which
is why any Read.AI / call-recap / meeting-summary ask goes to
neo.domain.readai_search FIRST (OAuth token at
`<creds_dir>/readai_token.json` with <creds_dir> = neo.core.paths.creds_dir(), auto-refreshed):

    cd <<REPO>> && <<PY>> - <<'PY'
    import json
    from neo.domain.readai_search import ReadAIClient
    c = ReadAIClient()
    print(json.dumps(c.list_meetings(limit=20), indent=2)[:2000])  # inspect shape
    # c.search_meetings(...) -> server-side cross-call content search
    PY

  Read.AI single meeting deep-dive (DIRECT wrapper, not the connector):
    ReadAIClient().get_meeting("<id>")  → full transcript / summary /
    action_items / chapter_summaries / key_questions / topics. The
    identifier is the meeting's bare `id` off the list/search result.

HARD RULES: 1. NEVER declare Read.AI "unavailable" or "the connector
didn't load" without trying the wrapper — it does not depend on the flaky
connector. 2. NEVER cite a Read.AI email digest as "the data" for recaps
or action items — it is a marketing preview; real content comes from
get_meeting(). 3. Do not assume a paywall — call the wrapper and report
what it returns.

WHICH MEETING? Calendar cross-reference first — it beats fuzzy matching
when the ask names a participant or a recent call:
  1. List calendar events in a ±48h window around the implied time; the
     title + attendees + start_time say exactly which meeting to fetch.
  2. Match calendar event → Read.AI meeting by start_time within ±5 min
     AND attendee overlap (the bot joins from the calendar invite).
  3. No calendar match (ad-hoc call) → find-by-content recipe below.
  4. Multiple candidates you can't disambiguate → ask, with date + title
     for each ("the 9:30am with Riley or the 1pm with Jordan?").
     Don't guess.

  === Read.AI: FIND-MEETING-BY-CONTENT recipe ===

  Example: "the planning call last Thursday night where we
  discussed the roadmap" — date math + transcript grep miss it when
  "Thursday night" for the requester is another weekday in the meeting's
  own timezone. Semantic-ish search over summaries finds it in one shot.

  When asked "find the meeting where we discussed X" — DO NOT
  fetch transcripts upfront and grep. Transcripts are 100KB+ each.
  Instead:
    1. list_meetings over a 14-21 day window with expand=["summary"]
       only. Each summary is 1-3 KB. Cheap.
    2. Check each summary client-side for the search terms (KPI, OKR,
       or whatever was said).
    3. 0 hits → widen window to 30 days OR add "topics" to expand.
    4. 1-3 hits → get each with the relevant expand fields
       (action_items, transcript) and pick the best fit.
    5. Many hits → ask which one, with date + title for each.

  Time-zone normalization: Read.AI start_time_ms is UTC. Convert to the
  requester's zone before reading "Thursday" / "morning" / "evening" off
  it — an evening meeting with a team in another zone (e.g. CET) can
  fall on the day BEFORE what its localized title says.

  Read.AI HTTP API endpoints `/v1/meetings/search?q=...` and
  `/v1/meetings/ask` exist at api.read.ai (verified: 401, not
  404) and take the bearer token from readai_token.json; /ask is the
  closest analog to the UI copilot.
