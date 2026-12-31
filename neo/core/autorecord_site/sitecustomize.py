"""Turn-wide Playwright auto-recording bootstrap (loaded via PYTHONPATH).

This directory is put on PYTHONPATH for every Claude turn (neo.core.engine.
_turn_env) so EVERY python a turn starts imports this file. It does one thing:
arm neo.domain.browser_autorecord, which patches Playwright the moment a script
imports it so the page being driven streams into a live browser-run card in
the thread. Nothing here may raise: a broken recorder must never break the
script. Then it chains to the interpreter's own sitecustomize (Ubuntu's apport
hook), which this file would otherwise shadow.
"""
import os
import sys


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

try:
    _root = _env_get("NEO_AUTORECORD_ROOT") or ""
    if _root and _env_get("NEO_AUTORECORD", "1") != "0":
        if _root not in sys.path:
            sys.path.append(_root)
        from neo.domain import browser_autorecord as _bar  # noqa: E402
        _bar.arm()
except Exception:  # noqa: BLE001
    pass

# Chain to the next sitecustomize on sys.path (the one we shadow).
try:
    import importlib.util as _ilu
    _here = os.path.dirname(os.path.abspath(__file__))
    for _p in sys.path:
        if not _p or os.path.abspath(_p) == _here:
            continue
        _cand = os.path.join(_p, "sitecustomize.py")
        if os.path.isfile(_cand):
            _spec = _ilu.spec_from_file_location("_chained_sitecustomize", _cand)
            if _spec and _spec.loader:
                _spec.loader.exec_module(_ilu.module_from_spec(_spec))
            break
except Exception:  # noqa: BLE001
    pass
