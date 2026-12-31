#!/usr/bin/env python3
"""Runs the Read.AI app's meeting sync. The code is the app's plugin; this path
stays because scheduled jobs and timers on a deployment have stored it."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.domain.app_plugins.readai.sync import main, sync  # noqa: E402,F401

if __name__ == "__main__":
    raise SystemExit(main())
