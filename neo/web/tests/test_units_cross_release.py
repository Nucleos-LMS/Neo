"""The promotion engine and neo/core/units.py can be from DIFFERENT releases.

tools/neo_promote.py loads units.py from disk on every call, after it has
fast-forwarded the deploy branch. So an OLD engine reads the NEW file (the
promotion that ships a format change) and a NEW engine can read an OLD file
(the rollback of that promotion). An old engine once
unpacked ``new_web, _ = mod.UNITS["web"]`` against a table of bare strings,
raised "too many values to unpack" after the fast-forward and before any
restart, and left the server half-promoted. These pin both directions.
"""
from __future__ import annotations

import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The access patterns of the engines shipped BEFORE the purge
# (tools/neo_promote.py _web_cutover_plan), verbatim in shape.
def _old_engine_standby(mod, unit: str) -> str:
    new_web, _legacy_web = mod.UNITS["web"]
    return mod.UNITS["web-standby"][0 if unit == new_web else 1]


def test_old_engine_reads_this_units_py(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_SYSTEMD_DIR", str(tmp_path))
    mod = _load(_ROOT / "neo" / "core" / "units.py", "_units_new_for_old_engine")
    assert _old_engine_standby(mod, "neo-web") == "neo-web-standby"
    for role, pair in mod.UNITS.items():
        new, legacy = pair              # every row unpacks as a pair
        assert new == legacy == mod.unit(role)
    assert mod.role_of("neo-web.service") == "web"


OLD_UNITS_PY = textwrap.dedent('''
    import os
    from pathlib import Path
    UNITS = {
        "web": ("neo-web", "echo-vulcan"),
        "web-standby": ("neo-web-standby", "echo-vulcan-standby"),
        "sessions": ("neo-sessions", "echo-sessions"),
    }
    SYSTEMD_DIR = Path(os.environ.get("NEO_SYSTEMD_DIR", "/etc/systemd/system"))
    def unit(role):
        new, legacy = UNITS[role]
        if (SYSTEMD_DIR / f"{new}.service").exists():
            return new
        return legacy
    def role_of(name):
        name = name[: -len(".service")] if name.endswith(".service") else name
        for role, pair in UNITS.items():
            if name in pair:
                return role
        return None
''')


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    spec = importlib.util.spec_from_file_location(
        "neo_promote", _ROOT / "tools" / "neo_promote.py")
    eng = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neo_promote", eng)
    spec.loader.exec_module(eng)
    assert Path(eng.__file__).resolve().parent == (_ROOT / "tools").resolve()
    return eng


def test_this_engine_reads_an_old_units_py(engine, tmp_path, monkeypatch):
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    (sysd / "neo-web.service").write_text("")
    monkeypatch.setenv("NEO_SYSTEMD_DIR", str(sysd))
    old_py = tmp_path / "old_units.py"
    old_py.write_text(OLD_UNITS_PY)
    old = _load(old_py, "_units_old_for_new_engine")
    monkeypatch.setattr(engine, "_units", lambda: old)
    assert engine._named("web") == "neo-web"
    assert engine._named("sessions") == "echo-sessions"   # not cut over here
    assert engine._named("not-ours") == "not-ours"


def test_engine_never_indexes_the_units_table():
    src = (_ROOT / "tools" / "neo_promote.py").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "mod.UNITS" not in code and "_units().UNITS" not in code
