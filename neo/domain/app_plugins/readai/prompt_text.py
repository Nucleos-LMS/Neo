"""Read.AI's words in the shared prompts. Data only: nothing is imported."""
from __future__ import annotations

SLOTS: dict[str, str] = {
    "wrapper_lines":
        "  - Read.AI → neo/domain/readai_search.py (skill: readai-wrapper).\n",
    "owned_wrappers_lead": "Read.AI, ",
    "tool_names_more": "readai, ",
}

SKILL_LABELS: dict[str, str] = {
    "mcp.readai": "Read.AI MCP",
    "wrapper.readai_search": "neo.domain.readai_search wrapper",
}

PROCEDURE_INDEX: dict[str, tuple[str, str]] = {
    "readai": ("meeting transcripts, call recaps, 'what was said on the call'", ""),
    "readai-wrapper": (
        "any Read.AI ask: the owned readai_search.py recipes, find-meeting-by-content, time zones",
        "Never declare Read.AI unavailable without trying the wrapper; never cite the email digest as the data.",
    ),
}

TOOL_ACCESS_SKILLS: tuple[str, ...] = ("readai-wrapper",)

# key -> (label, logo domain, words a reply may use for it)
KNOWN_TOOLS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "readai": ("Read.AI", "read.ai", ("readai", "read.ai", "read ai")),
}
