"""Regression tests for the Read.AI find-meeting-by-content recipe.

The case: a user asks for "the call last Thursday night where
we discussed the roadmap." Neo does literal date math on the user's own
timezone, pulls transcripts of that day's meetings, greps for
"KPI" and gets nothing — because the meeting is filed under a
different day (it was held in another time zone).
Read.AI's own search finds it in one shot via semantic search across
summaries; a date-anchored grep misses it.

Fix in shared_prompts.py::MCP_TOOL_ACCESS: explicit recipe teaching
the model to (a) widen the window, (b) fetch summaries only first
(cheap, 1-3 KB each vs 100KB+ transcripts), (c) grep summaries
client-side, (d) only then dive into matches with full transcript.
Plus timezone normalization warning so the model doesn't trust the
weekday in the user's request.

Also documents the Read.AI HTTP API endpoints for /v1/meetings/search
and /v1/meetings/ask which exist (they answer 401, not 404)
and are the proper copilot-equivalents — usable once a token is dropped
at <creds dir>/readai_token.json.
"""
from __future__ import annotations

import sys
from pathlib import Path
# always-on block into indexed PROCEDURE skills (skills/global/*.md, read on
# the turn they apply). The corpus below is everything the model is given for
# tool access — the inline block plus those skill bodies — so each rule is
# still asserted to exist where Neo reads it.
from neo.core.shared_prompts import tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = tool_access_corpus()


def test_find_by_content_recipe_present():
    """The recipe section header must exist so the model can find it
    by scanning the prompt."""
    assert "FIND-MEETING-BY-CONTENT" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must contain the FIND-MEETING-BY-CONTENT recipe"
    )


def test_recipe_references_real_failure():
    """Pin the failure that drove the recipe so future re-readers
    don't optimize it away. The recipe name and
    the KPI search must both be referenced."""
    assert "FIND-MEETING-BY-CONTENT recipe" in MCP_TOOL_ACCESS, (
        "recipe must keep its name"
    )
    assert "KPI" in MCP_TOOL_ACCESS, (
        "recipe must reference the KPI search that triggered the failure"
    )


def test_recipe_says_summaries_first_not_transcripts():
    """The whole point of the recipe: fetch summaries (cheap), not
    transcripts (expensive). If a future edit flips this back to
    'pull transcripts and grep,' the cost regresses badly."""
    body = MCP_TOOL_ACCESS
    assert 'expand=["summary"]' in body, (
        "recipe must instruct fetching summaries-only on the search pass"
    )
    # Normalize whitespace for the forbid phrase (line wrap can split it)
    normalized = " ".join(body.split())
    assert "DO NOT fetch transcripts upfront" in normalized, (
        "recipe must explicitly forbid fetching transcripts upfront"
    )


def test_recipe_widens_window_on_zero_hits():
    """If the first 14-day window misses, the recipe must escalate
    rather than surrender. Otherwise the model reverts to 'I can't
    find it' which is the original failure mode."""
    body = MCP_TOOL_ACCESS
    assert "widen window" in body.lower() or "30 days" in body, (
        "recipe must teach widening the search window on zero hits"
    )


def test_recipe_warns_about_timezone():
    """The 'Thursday' problem is fundamentally a timezone problem.
    Recipe must call this out so the model normalizes UTC → PT
    before pattern-matching weekday claims."""
    body = MCP_TOOL_ACCESS
    assert "Time-zone" in body or "timezone" in body.lower() or "UTC" in body, (
        "recipe must teach timezone normalization (Read.AI start_time_ms is UTC)"
    )
    # And specifically call out the standup held in another time zone
    assert "CET" in body, (
        "recipe must reference a team's timezone shift since "
        "that's the most common confusion"
    )


def test_recipe_documents_http_api_endpoints():
    """The Read.AI HTTP API has /v1/meetings/search and /v1/meetings/ask
    endpoints (verified 401 = exist + auth required). Document them so
    when a token lands, the model knows to use them — they're closer
    to the UI copilot than the structured-grep recipe."""
    body = MCP_TOOL_ACCESS
    assert "/v1/meetings/search" in body or "meetings/search" in body, (
        "must document the Read.AI HTTP search endpoint for future use"
    )
    assert "/v1/meetings/ask" in body or "meetings/ask" in body, (
        "must document the Read.AI HTTP ask endpoint (the copilot analog)"
    )
    assert "readai_token.json" in body, (
        "must document the credential path the token would land at"
    )


def test_recipe_id_param_is_correct():
    """The deep-dive recipe must identify a meeting by its bare `id`.

    History: the original bug was docs saying ``meeting_id="<ULID>"`` when
    the MCP kwarg was ``id=``. An earlier change then retargeted
    the recipe from the flaky claude.ai connector to the owned wrapper, so
    the call is now the POSITIONAL ``ReadAIClient().get_meeting("<id>")``
    and there is no ``id=`` kwarg to pin. The invariant that actually
    mattered survives and is still pinned: the identifier is the meeting's
    `id`, and ``meeting_id`` is never used.
    """
    body = MCP_TOOL_ACCESS
    deep_dive_idx = body.find("Read.AI single meeting deep-dive")
    assert deep_dive_idx > 0
    section = body[deep_dive_idx:deep_dive_idx + 400]
    # The owned wrapper is the documented deep-dive path...
    assert "ReadAIClient" in section and "get_meeting(" in section, (
        "deep-dive recipe must call the owned wrapper's get_meeting()"
    )
    # ...taking the meeting's bare id as its argument.
    assert '"<id>"' in section or "'<id>'" in section, (
        "deep-dive recipe must show the meeting's bare `id` as the argument"
    )
    # and never the wrong name
    assert "meeting_id" not in section, (
        "the identifier is `id`, not `meeting_id` — recipe must not regress"
    )


def test_recipe_does_not_recommend_eager_transcript_pulls():
    """A natural mis-edit would be 'just pull all transcripts and grep'.
    That's expensive (each transcript is 100+ KB) and was the failed
    approach. Pin against it."""
    body = MCP_TOOL_ACCESS
    # Either the explicit forbid is present (best) or the cheap-first path is
    normalized = " ".join(body.split())
    forbid = "DO NOT fetch transcripts upfront" in normalized
    cheap_first = "Each summary is 1-3 KB" in body or "summaries are 1-3" in body.lower()
    assert forbid or cheap_first, (
        "recipe must explicitly contrast cheap-summary vs expensive-transcript "
        "so a future edit doesn't regress the cost story"
    )
