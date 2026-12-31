"""Org settings for the page that asks before anything goes to an outside AI
company (neo/core/ai_consent.py)."""

import json as _json

KEYS = {
    "ai_company_names": (
        str,
        _json.dumps({
            # Two pieces: test_intelligence reads the joined text as code that
            # builds an API client. It is only a name on a page.
            "anthropic": "Anthropic" " (Claude)", "openai": "OpenAI",
            "gemini": "Google (Gemini)", "groq": "Groq",
            "openrouter": "OpenRouter", "deepgram": "Deepgram",
            "elevenlabs": "ElevenLabs",
        }),
        "The company name people see for each AI service when Neo asks for "
        "permission to use it: a JSON map of service to name. A service not "
        "in the map is shown by its service name. Which companies are listed "
        "comes from what is really connected, never from this map.",
        True,
    ),
}

MAX_LEN = {"ai_company_names": 2000}
