#!/usr/bin/env python3
"""Enroll a fresh Neo instance with its update feed (install.sh step_feed).

    feed_enroll.py <feed-url> <invite> [<email>] [--data-dir DIR]

Runs with the release's venv, as the service user, with the instance env
loaded. Prints ``{"instance_id": ..., "channel": ...}`` on success and exits
0; prints one ``feed enrollment failed: <reason>`` line on stderr and exits 1
otherwise. Already enrolled is success (exit 0): re-running the installer
must not turn a working box into a warning.

Why a file and not a ``python -c`` string inside install.sh:
the inline call passed ``data_dir=`` to ``FeedClient``, whose
parameter is ``data_dir_``. Every enrollment raised TypeError, the installer
swallowed it into a one-line log, and instances silently ran public-channel
only. A real module is importable by the test suite, which binds this exact
call against the real signature.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def enroll(feed_url: str, invite: str, email: str = "", *,
           data_dir: str | os.PathLike | None = None, urlopen=None) -> dict:
    """Redeem ``invite`` against ``feed_url``. ``data_dir`` defaults to the
    client's own (``$NEO_DATA``, via neo.core.paths)."""
    from neo.core.neo_feed_client import FeedClient

    # Positional on purpose: the constructor's first parameter is spelled
    # ``data_dir_`` (``data_dir`` is the module function it shadows).
    client = FeedClient(data_dir, urlopen=urlopen)
    if client.meta().get("instance_id"):
        meta = client.meta()
        return {"instance_id": meta["instance_id"], "channel": meta.get("channel"),
                "already_enrolled": True}
    return client.redeem(feed_url, invite, email=email)


def main(argv: list[str] | None = None, *, urlopen=None) -> int:
    ap = argparse.ArgumentParser(prog="feed_enroll.py")
    ap.add_argument("feed_url")
    ap.add_argument("invite")
    ap.add_argument("email", nargs="?", default="")
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args(argv)
    try:
        out = enroll(args.feed_url, args.invite, args.email,
                     data_dir=args.data_dir, urlopen=urlopen)
    except Exception as e:  # noqa: BLE001 — every failure becomes one line
        status = getattr(e, "status", None)
        reason = f"{type(e).__name__}: {e}"
        if status:
            reason += f" (HTTP {status})"
        print(f"feed enrollment failed: {reason}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
