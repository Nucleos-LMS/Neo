"""Slack, plugged into the unified layer like any app.

The unified mechanisms (``neo.core.outbound`` — the one outbound door;
``neo.core.outbound_gate`` — the sensitivity gate; ``neo.core.card_view`` —
what a card says; ``neo.domain.app_targets`` — destination labels) name no
provider. This package is the Slack half, registered against the ``slack``
record (``neo/domain/app_records/slack.json``):

  * :mod:`.transmit` — ``slack_api.post_message`` as the door's sender;
  * :mod:`.gate`     — the Block Kit approval card + owner DM targets;
  * :mod:`.cards`    — a card view rendered as Block Kit;
  * :mod:`.target`   — Slack ids (U…/C…/G…/D…, ``<@U…>``) as people read them;
  * :mod:`.approval` — the Block Kit approval DM (``approvals.approval_blocks``);
  * :mod:`.org_keys` — the org's Slack keys: checked, then saved, by an admin;
  * :mod:`.prompt_text` / :mod:`.prompts` — Slack's text in the unified
    prompts (``neo.core.app_prompts``) and the Slack surface's composer.

The submodules keep the public names of the pre-S3 ``neo.core.slack_*`` /
``neo.domain.slack_target`` modules, so callers and their tests patch the
same attributes they always did.
"""
from __future__ import annotations

from .org_keys import (check_org_keys, org_key_secrets,  # noqa: F401
                       org_key_values, org_keys_saved)
from .target import MENTION_RE, mention_name, resolve_target  # noqa: F401

SLUG = "slack"

#: neo.domain.org_setup: said before the app is removed.
ORG_KEYS_KEPT = ("The keys set up for everyone stay saved, and the Neo bot keeps "
                 "answering in Slack until you remove it there.")

#: neo.core.card_view: a "slack" card is a MESSAGE card — rendered and sent
#: through one destination/body resolution (card_view.target_of/body_of), and
#: never armed when that resolution is ambiguous or empty.
MESSAGE_CARD = True

# --- neo.core.approvals: the approval card on this app's wire --------------


def approval_blocks(**kw) -> list[dict]:
    from .approval import approval_blocks as build

    return build(**kw)


# --- neo.core.app_prompts: prompt text is plugin CODE, never record data ----
# prompt_slots/skill_labels are read while neo.core.shared_prompts is still
# importing, so they touch only the pure-data module.


def prompt_slots() -> dict[str, str]:
    from .prompt_text import SLOTS

    return SLOTS


def skill_labels() -> dict[str, str]:
    from .prompt_text import SKILL_LABELS

    return SKILL_LABELS


def procedure_index() -> dict[str, tuple[str, str]]:
    from .prompt_text import PROCEDURE_INDEX

    return PROCEDURE_INDEX


def indexed_surfaces() -> tuple[str, ...]:
    from .prompt_text import INDEXED_SURFACES

    return INDEXED_SURFACES


PROMPT_EXPORTS = ("build_slack_prompt", "SLACK_PROMPT",
                  "FORWARDED_MESSAGE_RULES", "SLACK_OUTPUT_POLICY")


def prompt_export(name: str):
    from . import prompts

    return getattr(prompts, name)


# --- neo.core.app_capabilities ----------------------------------------------

def contact_source():
    from neo.core.app_capabilities import ContactSource
    from neo.domain import app_credentials

    from . import contacts

    # The lookup uses the ORG's bot client, so "connected" is the org's flag.
    return ContactSource(
        source=SLUG, label="Slack", order=50,
        connected=lambda viewer: app_credentials.org_flag_on(SLUG),
        lookup=contacts.lookup)
