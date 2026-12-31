"""Sync Read.AI meetings into the local cache (readai_meetings in state.db).

Read.AI has no semantic search API, so we mirror meeting content locally and
search it (see client.py). This script keeps that mirror fresh:

  - Page through list_meetings newest-first (cursor = last meeting's ULID).
  - For each meeting not yet cached, fetch get_meeting_by_id (summary +
    action_items + transcript) and upsert.
  - Stop paging as soon as we hit a meeting already in cache (the list is
    reverse-chronological, so everything past it is older and already synced)
    OR when --max-pages is reached.

Exit codes: 0 on success, 1 ONLY on a credential failure (missing/unrefreshable
token). A single per-meeting error (e.g. a 500 on one get_meeting) is logged
and the run continues — one bad meeting must not strand the whole sync.

Run from cron via the readai-sync timer unit (every 30 min; see neo/core/units.py).
"""
from __future__ import annotations

import argparse
import logging
import time

from .client import (
    DEFAULT_CLIENT_CONFIG_PATH,
    DEFAULT_TOKEN_PATH,
    ReadAIClient,
    ReadAICredentialError,
    meeting_to_row,
)

log = logging.getLogger("readai_sync")


def sync(client: ReadAIClient, *, max_pages: int = 5, limit: int = 10) -> dict:
    """Run one sync pass. Returns a counts dict {fetched, new, skipped, errors}.

    Raises ReadAICredentialError up to the caller (which exits non-zero);
    per-meeting errors are caught here and counted, never raised."""
    fetched = new = skipped = errors = 0
    cursor: str | None = None
    stop = False
    for page in range(max_pages):
        page_result = client.list_meetings(limit=limit, cursor=cursor)
        meetings = page_result["meetings"]
        if not meetings:
            break
        for m in meetings:
            mid = m.get("id")
            if not mid:
                continue
            fetched += 1
            if client.store.has_readai_meeting(mid):
                # Reverse-chronological list — first cached id means the rest
                # is already synced. Stop here instead of refetching history.
                skipped += 1
                stop = True
                break
            try:
                full = client.get_meeting(mid)
                client.store.upsert_readai_meeting(
                    **meeting_to_row(full, now=int(time.time()))
                )
                new += 1
            except Exception:
                errors += 1
                log.exception("readai_sync: failed to fetch/upsert meeting %s", mid)
        if stop:
            break
        cursor = page_result["next_cursor"]
        if not cursor:
            break
    return {"fetched": fetched, "new": new, "skipped": skipped, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-pages", type=int, default=5,
        help="Max list_meetings pages to walk before stopping (default 5; the "
             "API caps page size at 10, so 5 pages ≈ 50 meetings).",
    )
    parser.add_argument(
        "--limit", type=int, default=10,
        help="Meetings per page (capped at 10 by the API).",
    )
    parser.add_argument("--token-path", default=str(DEFAULT_TOKEN_PATH))
    parser.add_argument(
        "--client-config", default=str(DEFAULT_CLIENT_CONFIG_PATH)
    )
    parser.add_argument(
        "--db-path", default=None,
        help="state.db path (defaults to NEO_STATE_DB or the data dir's state.db).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )

    try:
        client = ReadAIClient(
            token_path=args.token_path,
            client_config_path=args.client_config,
            db_path=args.db_path,
        )
        counts = sync(client, max_pages=args.max_pages, limit=args.limit)
    except ReadAICredentialError:
        log.exception("readai_sync: credential failure — aborting")
        return 1

    log.info(
        "readai_sync: done fetched=%d new=%d skipped=%d errors=%d",
        counts["fetched"], counts["new"], counts["skipped"], counts["errors"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
