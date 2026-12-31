"""Fake a module's attributes for one test.

Older tests swapped a whole module in ``sys.modules`` under a bare name
(``"ms_graph"``), because product code once did ``import ms_graph`` off a
second sys.path root. Product code now imports one canonical module
(``from neo.domain import ms_graph``), so a whole-module swap would either
miss (bare name) or strip every helper the code also imports from it.
``modswap`` lays the double's public attributes over the REAL canonical
module instead; monkeypatch restores them after the test.
"""
from __future__ import annotations

import importlib
import sys

CANONICAL = {
    "connections": "neo.core.connections",
    "ms_graph": "neo.domain.ms_graph",
    "org_apps": "neo.domain.org_apps",
    "slack_api": "neo.channels.slack.slack_api",
}


def modswap(monkeypatch, name: str, double) -> None:
    real = importlib.import_module(CANONICAL.get(name, name))
    # dir(double) AND dir(type(double)), then getattr: a double may be a class,
    # an instance, or a ModuleType subclass (whose dir() hides class methods);
    # getattr hands back the bound/callable form.
    for attr in sorted(set(dir(double)) | set(dir(type(double)))):
        if not attr.startswith("__"):
            monkeypatch.setattr(real, attr, getattr(double, attr), raising=False)
    # Frozen pre-move fixtures (frozen_s3/) still ``import <name>`` bare; give
    # them the double under that name, exactly as the old swap did.
    if name in CANONICAL:
        monkeypatch.setitem(sys.modules, name, double)
