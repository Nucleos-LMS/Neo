"""`python3 -m neo.web` — boot the FastAPI app on 127.0.0.1:8765.

Matches a sibling service's local-dev port so muscle memory carries
over. Production runs through the `neo-web` systemd unit (rendered by the
installer; see neo/core/units.py) on 127.0.0.1:8443 behind Caddy +
Cloudflare Access.
"""
from __future__ import annotations

import os

import uvicorn

from .app import create_app


def main() -> None:
    host = os.environ.get("VULCAN_HOST", "127.0.0.1")
    port = int(os.environ.get("VULCAN_PORT", "8765"))
    # Bound the shutdown drain. Unbounded, uvicorn waited for
    # every long-poll and websocket to close on its own — 23 s at the
    # promotion, all of it a 502 window because the listener
    # closes first. With the cutover standby in front the drain is invisible,
    # but a cap keeps `systemctl restart` (and the promotion) short either way.
    # 30 s, not less: long-polls run ~25 s and should end on their own; a
    # cancelled in-flight POST is not retried by nginx (non-idempotent).
    graceful = float(os.environ.get("NEO_WEB_GRACEFUL_SECS", "30") or 30)
    uvicorn.run(create_app(), host=host, port=port, log_level="info",
                timeout_graceful_shutdown=graceful if graceful > 0 else None)


if __name__ == "__main__":
    main()
