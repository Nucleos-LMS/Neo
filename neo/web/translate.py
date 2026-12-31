"""Subtitle translation for the live-subtitles page.

``/static/subtitles/`` transcribes 5-second clips of whatever the mic hears
(``transcribe.py``) and sends each one here to come back as English. It is a
plain Anthropic Messages call over HTTPS — no MCP/tools — so it runs in-process
under the web app, the same shape as ``task_search.py``.

Two things make this more than a dumb per-chunk translate:

* **Context.** The previous couple of lines ride along, so pronouns, gender
  agreement, and running gags survive a chunk boundary. Translating a 5-second
  fragment cold produces mush.
* **Overlap dedupe.** Clip boundaries don't respect sentences, so the model is
  told to translate only what is NEW relative to the context it was given.
  Cheaper and far more robust than string-matching ASR output, which never
  repeats a phrase quite the same way twice.

Latency is the whole game here (the text is chasing a film), so this runs on
the fast model and caps its own output length.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
# the web app runs with the repo root as cwd, but a test or a script may not — and
# ``neo`` has to resolve from the repo root.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import intelligence  # noqa: E402

_MAX_INPUT_CHARS = 2000
_MAX_CONTEXT_CHARS = 600

# Same guard as transcribe._LANG_RE: these land in a prompt, so keep them to
# real language codes rather than free-form caller text.
_LANG_RE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")

_SYSTEM = (
    "You translate live speech into subtitles for someone watching a film or "
    "listening to a conversation in a language they do not speak.\n\n"
    "Rules:\n"
    "- Output ONLY the translation. No preamble, no quotes, no notes, no "
    "romanization of the original.\n"
    "- Translate meaning, not words. Idioms, slang, and regional dialect "
    "become the natural equivalent a subtitler would write. Comedy stays "
    "funny; keep the register (crude stays crude).\n"
    "- The input is raw speech-to-text of a short clip, so it may be "
    "misheard, cut off mid-sentence, or missing punctuation. Infer what was "
    "most likely said and translate that. Never transcribe your confusion.\n"
    "- You may be shown the PREVIOUS lines for continuity. Translate ONLY the "
    "new text. If the new text repeats the tail of the previous lines, skip "
    "the repeated part and translate the remainder.\n"
    "- If the new text carries no translatable content (silence, noise, a "
    "fragment already covered by the context), reply with exactly NONE and "
    "nothing else.\n"
    "- Never describe what you are doing or why. No stage directions, no "
    "parenthetical notes, no apologies — only the subtitle text or NONE.\n"
    "- Keep it to at most two short subtitle lines."
)

# Models are poor at emitting a genuinely empty completion: asked for "nothing"
# they reliably answer "(No output - this repeats the previous line)", which
# would render on screen AS A SUBTITLE. So we ask for a sentinel instead, and
# still defensively drop any wholly-parenthetical reply.
_NONE_RE = re.compile(r"^\W*none\W*$", re.IGNORECASE)
_META_RE = re.compile(r"^\s*[\(\[].*[\)\]]\s*$", re.DOTALL)


def _clean(out: str) -> str:
    """Map the model's 'nothing to say' answers onto a real empty string."""
    out = out.strip()
    if not out or _NONE_RE.match(out) or _META_RE.match(out):
        return ""
    return out


async def translate(
    text: str,
    *,
    source_lang: str = "it",
    target_lang: str = "en",
    context: str = "",
    requester: str | None = None,
) -> tuple[str, str | None]:
    """Translate one subtitle chunk.

    Returns ``(text, None)`` on success — where ``text`` may legitimately be
    "" when the chunk was silence or a duplicate of ``context`` — or
    ``("", err)`` with err in ``{"translate_unconfigured", "translate_failed",
    "bad_lang"}``.
    """
    text = (text or "").strip()[:_MAX_INPUT_CHARS]
    if not text:
        return "", None
    if not _LANG_RE.match(source_lang) or not _LANG_RE.match(target_lang):
        return "", "bad_lang"
    # FOR the signed-in person watching the subtitles.
    if not intelligence.configured(requester=requester):
        return "", "translate_unconfigured"

    context = (context or "").strip()[-_MAX_CONTEXT_CHARS:]
    parts = [f"Source language: {source_lang}. Target language: {target_lang}."]
    if context:
        parts.append(
            "PREVIOUS lines, already subtitled (context only — do not "
            f"re-translate):\n{context}"
        )
    parts.append(f"NEW text to translate:\n{text}")

    out = await intelligence.acomplete(
        "\n\n".join(parts),
        purpose="translate",
        max_tokens=300,
        system=_SYSTEM,
        timeout=20,
        requester=requester,
    )
    if out is None:  # any failure degrades to a clean error code
        return "", "translate_failed"
    return _clean(out), None
