"""The ``/static`` roots, in serving order.

Two directories answer ``/static/<path>``:

1. ``paths.runtime_static_dir()`` (``<data>/static``): untracked files an
   install publishes (desktop builds, staged site previews, landing shots).
2. ``paths.static_dir()`` (``<home>/neo/web/static``): the tracked assets
   that ship with the code.

The runtime copy of a file wins, so a published build can replace a tracked
one, and a fresh install with no runtime dir still serves every tracked asset.
"""
from __future__ import annotations

from pathlib import Path

from starlette.staticfiles import StaticFiles

from neo.core import paths


def static_roots() -> list[Path]:
    """Every directory /static is served from, runtime first."""
    return [paths.runtime_static_dir(), paths.static_dir()]


def find_static(rel: str) -> Path | None:
    """The file (or directory) ``/static/<rel>`` resolves to, or None.

    Refuses anything that escapes its root (``..``, an absolute ``rel``)."""
    rel = rel.lstrip("/")
    for root in static_roots():
        try:
            base = root.resolve()
            cand = (root / rel).resolve()
            cand.relative_to(base)
            if cand.exists():
                return cand
        except (ValueError, OSError):  # OSError: a name longer than the disk allows
            continue
    return None


class MultiStaticFiles(StaticFiles):
    """StaticFiles over several directories, searched in order.

    Starlette already walks ``all_directories`` in order for every lookup
    (and for the ``html=True`` index fallback); this only sets that list.
    A directory that does not exist yet is skipped per request, so a runtime
    dir created after boot starts serving without a restart."""

    def __init__(self, *, directories: list[Path], html: bool = False) -> None:
        dirs = [str(d) for d in directories]
        existing = next((d for d in dirs if Path(d).is_dir()), dirs[-1])
        super().__init__(directory=existing, html=html, check_dir=False)
        self.all_directories = dirs
