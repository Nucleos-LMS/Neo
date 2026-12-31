"""Neo — the unified platform layout (docs/history/MOVES.md).

Importing ``neo`` puts the code root on ``sys.path`` exactly once, so a
script started from a subdirectory still resolves ``neo.*`` imports.
"""
import sys as _sys
from pathlib import Path as _Path

_ROOT = str(_Path(__file__).resolve().parent.parent)
if _ROOT not in _sys.path:
    _sys.path.append(_ROOT)
