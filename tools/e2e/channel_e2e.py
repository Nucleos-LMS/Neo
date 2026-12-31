"""Compatibility shim: the channel e2e harness moved to tools/e2e/tests/.

A promotion engine deployed before that move still looks for the harness at
this path in the CANDIDATE tree. This forwards to the real file so that
engine can gate the branch that teaches it the new path. Safe to delete once
every deployed neo_promote.py points at tools/e2e/tests/channel_e2e.py.
"""
import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parent / "tests" / "channel_e2e.py"),
                   run_name="__main__")
