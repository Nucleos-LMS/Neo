"""USD per million tokens, by model id — so the spend ledger can price a
call the moment it finishes, without a second request to anyone.

Anthropic first-party API rates as published for the current line-up
(re-read from platform.claude.com pricing, 2026-12-23). Keys are model id
PREFIXES: the API's dated ids (``claude-haiku-4-5-20251001``) and the bare
ones (``claude-haiku-4-5``) price the same, and a longer prefix always wins
so ``claude-opus-5-6`` is never priced as ``claude-opus-5``. A suffix that
looks like a NEWER VERSION (``claude-fable-5-2`` against a table that only
knows ``claude-fable-5``) does NOT match: an unknown version is unpriced,
never billed at its predecessor's rate.

A model that is not here is UNPRICED: ``usd_for`` returns None, the ledger
stores the tokens with a NULL cost, and the summary counts the call as
unpriced. It never invents a number — a wrong dollar figure on a spend
dashboard is worse than an honest gap. External providers (GPT, Gemini,
Groq, OpenRouter) are unpriced until someone reads their rate card — the
OpenAI and Gemini rows below were read from the vendors' own pricing pages
on 2026-12-13; add others through ``ECHO_MODEL_PRICES_JSON`` without a
deploy:

    ECHO_MODEL_PRICES_JSON='{"gpt-5.4": [1.25, 10.0], "gpt-5.4-mini": [0.25, 2.0]}'

Each value is ``[input, output]`` or ``[input, output, cache_read]`` in USD
per million tokens; an env entry overrides a built-in one of the same key.
"""
from __future__ import annotations

import json
import os
import re
from typing import Optional
from neo.core.config import env_get

# prefix -> (input $/M, output $/M, cache-read $/M)
# Every Claude row (incl. cache reads) re-read from platform.claude.com
# pricing on 2026-12-23. Mythos rows are limited-availability (verified orgs
# only) but bill like their Fable twins.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-mythos-5-2": (8.0, 40.0, 0.20),
    "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-mythos-5": (10.0, 50.0, 1.0),
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.5),
    "claude-opus-4-8": (5.0, 25.0, 0.5),
    "claude-opus-4-7": (5.0, 25.0, 0.5),
    "claude-opus-4-6": (5.0, 25.0, 0.5),
    "claude-opus-4-5": (5.0, 25.0, 0.5),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.2),
    "claude-sonnet-4-6": (3.0, 15.0, 0.3),
    # Base tier: prompts <= 100K tokens. Over that, LONG_CONTEXT below.
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.1),
    # OpenAI, developers.openai.com/api/docs/pricing (Standard tier, short
    # context <=272K input; long context bills higher and is not modelled).
    "gpt-6.3-astra": (8.0, 40.0, 0.40),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    # Gemini, aistudio.google.com/docs/pricing (paid tier). gemini-3.8-flash
    # is an introductory rate through 2026-12-31; Google lists $1.50/$7.50
    # ($0.15 cache) from 2027-01-01 — update this row then.
    "gemini-4-carbon": (4.0, 20.0, 0.20),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
}

# Long-context tiers: prefix -> (threshold, rates). A request whose TOTAL
# prompt (input + cache read + cache write tokens) is OVER the threshold bills
# the whole request at the higher rates. Only Haiku 5.5 has one today.
LONG_CONTEXT: dict[str, tuple[int, tuple[float, float, float]]] = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05)),
}

# Cache WRITES bill at 1.25x input on every Anthropic model.
_CACHE_WRITE_FACTOR = 1.25


def _env_prices() -> dict[str, tuple[float, float, float]]:
    raw = env_get("NEO_MODEL_PRICES_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    out: dict[str, tuple[float, float, float]] = {}
    if not isinstance(data, dict):
        return out
    for key, val in data.items():
        try:
            nums = [float(x) for x in val]
        except (TypeError, ValueError):
            continue
        if len(nums) == 2:
            nums.append(nums[0] / 10.0)
        if len(nums) == 3:
            out[str(key).strip().lower()] = (nums[0], nums[1], nums[2])
    return out


def _match(m: str, table: dict) -> Optional[str]:
    # Longest prefix wins: "claude-opus-5-6" before "claude-opus-5".
    for prefix in sorted(table, key=len, reverse=True):
        if m == prefix or (m.startswith(prefix) and _same_model_suffix(m[len(prefix):])):
            return prefix
    return None


def rate_for(model: str, prompt_tokens: int = 0) -> Optional[tuple[float, float, float]]:
    """The (input, output, cache_read) $/M for ``model``, or None.

    ``prompt_tokens`` is the request's total prompt (input + cache read +
    cache write); over a model's LONG_CONTEXT threshold the long tier wins.
    An env override of the same id replaces both tiers (it is one flat rate).
    """
    m = (model or "").strip().lower()
    # A neo/claude-* id is the same model billed at the same rate — only the
    # harness differs (providers.NEO_CLAUDE_PREFIX).
    if m.startswith("neo/"):
        m = m[len("neo/"):]
    if not m:
        return None
    env = _env_prices()
    table = dict(PRICES)
    table.update(env)
    prefix = _match(m, table)
    if prefix is None:
        return None
    tier = LONG_CONTEXT.get(prefix)
    if tier and prefix not in env and int(prompt_tokens or 0) > tier[0]:
        return tier[1]
    return table[prefix]


# What may follow a priced id and still be the SAME model: a date snapshot
# (-20251001, -2026-03-05), a context tag ([1m]) or a platform version (@...).
# Anything else — "-2" (fable-5-2 vs fable-5), "-healthcare", "-mini",
# ".5" — is a different model and stays unpriced unless it has its own row.
_SAME_MODEL_SUFFIX = re.compile(r"^(?:-\d{8}|-\d{4}-\d{2}-\d{2})?(?:\[[^\]]*\]|@.*)?$")


def _same_model_suffix(rest: str) -> bool:
    return bool(_SAME_MODEL_SUFFIX.match(rest))


def usd_for(
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    prompt_tokens: Optional[int] = None,
) -> Optional[float]:
    """Dollars for one call, or None when the model has no known rate.

    The arguments are ONE request's usage (every caller prices per API
    call), so their prompt-side sum picks the long-context tier.
    ``prompt_tokens`` overrides that sum when a caller passes only part of
    the cache writes here (job_cost bills 1-hour writes itself)."""
    if prompt_tokens is None:
        prompt_tokens = (int(input_tokens or 0) + int(cache_read_tokens or 0)
                         + int(cache_write_tokens or 0))
    rate = rate_for(model, prompt_tokens)
    if rate is None:
        return None
    inp, out, cache = rate
    usd = (
        (int(input_tokens or 0) * inp)
        + (int(output_tokens or 0) * out)
        + (int(cache_read_tokens or 0) * cache)
        + (int(cache_write_tokens or 0) * inp * _CACHE_WRITE_FACTOR)
    ) / 1_000_000.0
    return round(usd, 8)
