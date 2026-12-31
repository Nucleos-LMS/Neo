"""Read.AI, plugged into the unified layer like any app.

  * :mod:`.client`      the cached-meetings client (token refresh, the two calls);
  * :mod:`.connect`     the sign-in routes under ``/auth/readai``;
  * :mod:`.sync`        fills the local meeting cache on a schedule;
  * :mod:`.followups`   the triage job's net-new meeting scan;
  * :mod:`.prompt_text` this app's text in the shared prompts.

``old_names.json`` lists the module names these had under ``neo.domain`` before;
skills and app scripts saved on a deployment still use them."""
from __future__ import annotations

SLUG = "readai"


# --- neo.core.app_capabilities ----------------------------------------------

def web_router():
    from .connect import router

    return router


def meeting_source():
    from neo.core.app_capabilities import MeetingSource

    def open_client(store=None):
        from .client import ReadAIClient

        return ReadAIClient(store=store) if store is not None else ReadAIClient()

    def to_row(full, now=None):
        from .client import meeting_to_row

        return meeting_to_row(full, now=now)

    def scan(client, **kw):
        from . import followups

        return followups.scan_readai_followups(client, **kw)

    def render(result):
        from . import followups

        return followups.render_followups_message(result)

    return MeetingSource(
        source=SLUG,
        label="Read.AI",
        hosts=("app.read.ai", "read.ai"),
        open_client=open_client,
        to_row=to_row,
        scan_followups=scan,
        render_followups=render,
        capture_step=(
            "calling the Read_AI create_meeting_agent MCP "
            "tool with the join URL + start time (idempotent — safe if already "
            "ensured)"),
    )


def scheduled_jobs() -> tuple[dict, ...]:
    # tools/readai_sync.py is the path deployments have stored.
    return ({"slug": "readai_sync", "display_name": "Read.AI meeting sync",
             "argv": ["python", "tools/readai_sync.py"], "cwd": ".",
             "every_secs": 1800, "active_days": None, "active_hours": None,
             "tz": None, "timeout_secs": 900, "origin": "neo-readai-sync.timer"},)


def skill_rows():
    from neo.core.app_capabilities import SkillRow

    return (
        SkillRow("mcp.readai", "Read.AI", "meetings", "readai:read",
                 connections=("Read.AI",), after="mcp.notion"),
        SkillRow("wrapper.readai_search", "Read.AI local cache", "meetings",
                 "readai_enabled.flag", connections=("Read.AI",),
                 after="wrapper.clickup"),
    )


# --- neo.core.app_prompts: read while the prompts are still importing, so ---
# --- these touch only the pure-data module.                               ---

def prompt_slots() -> dict[str, str]:
    from .prompt_text import SLOTS

    return SLOTS


def skill_labels() -> dict[str, str]:
    from .prompt_text import SKILL_LABELS

    return SKILL_LABELS


def procedure_index() -> dict[str, tuple[str, str]]:
    from .prompt_text import PROCEDURE_INDEX

    return PROCEDURE_INDEX


def tool_access_skills() -> tuple[str, ...]:
    from .prompt_text import TOOL_ACCESS_SKILLS

    return TOOL_ACCESS_SKILLS


def known_tools() -> dict[str, tuple[str, str, tuple[str, ...]]]:
    from .prompt_text import KNOWN_TOOLS

    return KNOWN_TOOLS
