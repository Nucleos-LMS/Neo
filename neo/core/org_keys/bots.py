"""Org settings for Bots (labs, Phase 1)."""

KEYS = {
    # The org facts a bot charter and its evals fill in (neo/domain/bots_evals.py):
    # {"company", "owner", "approver", "brand_terms": [...], "locked_stats": [...]}.
    # Empty = neutral roles and an empty stats ledger (every stat claim fails L1).
    "bots_charter_overlay": (
        str, "",
        "Bots: JSON object of org facts the charters and evals use: company, "
        "owner, approver, brand_terms (one-word brand spellings) and "
        "locked_stats (the only public figures a bot may state).",
        True,
    ),
}

MAX_LEN = {"bots_charter_overlay": 8000}
