"""Playwright's browser cache is resolved in ONE place (neo.core.paths) and is
never a directory that does not exist when a real one does.

Regression: with the service account defaulting to `neo` on a box that still
runs as the old account, the pane pointed Playwright at <data>/home/.cache,
which is empty, and every browser launch became a 60s timeout."""
from __future__ import annotations

from neo.core import paths


def _no_env(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(paths, "_layout", lambda: {})


def test_env_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "pw"))
    assert paths.playwright_browsers_dir() == str(tmp_path / "pw")


def test_layout_key_is_read(monkeypatch, tmp_path):
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(paths, "_layout", lambda: {"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "x")})
    assert paths.playwright_browsers_dir() == str(tmp_path / "x")
    assert "PLAYWRIGHT_BROWSERS_PATH" in paths._LAYOUT_KEYS


def test_existing_user_cache_beats_missing_service_cache(monkeypatch, tmp_path):
    _no_env(monkeypatch)
    svc, me = tmp_path / "svc", tmp_path / "me"
    (me / ".cache" / "ms-playwright").mkdir(parents=True)
    monkeypatch.setattr(paths, "service_home", lambda: str(svc))
    monkeypatch.setenv("HOME", str(me))
    assert paths.playwright_browsers_dir() == str(me / ".cache" / "ms-playwright")


def test_service_cache_first_when_it_exists(monkeypatch, tmp_path):
    _no_env(monkeypatch)
    svc, me = tmp_path / "svc", tmp_path / "me"
    (svc / ".cache" / "ms-playwright").mkdir(parents=True)
    (me / ".cache" / "ms-playwright").mkdir(parents=True)
    monkeypatch.setattr(paths, "service_home", lambda: str(svc))
    monkeypatch.setenv("HOME", str(me))
    assert paths.playwright_browsers_dir() == str(svc / ".cache" / "ms-playwright")


def test_mutation_nothing_exists_falls_to_service_path(monkeypatch, tmp_path):
    _no_env(monkeypatch)
    monkeypatch.setattr(paths, "service_home", lambda: str(tmp_path / "svc"))
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    assert paths.playwright_browsers_dir() == str(tmp_path / "svc" / ".cache" / "ms-playwright")


def test_installer_downloads_chromium_and_records_it(tmp_path, monkeypatch):
    from neo.install import neo_update as nu
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    layout = nu.Layout(root=str(tmp_path / "prefix"), data=str(tmp_path / "data"),
                       etc=str(tmp_path / "etc"))
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    seen = []

    class R:
        returncode = 0
        stdout = stderr = ""

    def run(cmd, **kw):
        seen.append((cmd, kw.get("env", {}).get("PLAYWRIGHT_BROWSERS_PATH")))
        return R()

    got = nu.ensure_browsers(venv, layout, run)
    assert got == str(tmp_path / "prefix" / "ms-playwright")
    assert seen == [([str(venv / "bin" / "python"), "-m", "playwright", "install", "chromium"], got)]
    rel = tmp_path / "rel"
    rel.mkdir()
    (tmp_path / "etc").mkdir()
    text = nu.write_layout(rel, layout, "neo").read_text()
    assert f"PLAYWRIGHT_BROWSERS_PATH={got}\n" in text


def test_installer_browser_failure_is_not_fatal(tmp_path):
    from neo.install import neo_update as nu
    layout = nu.Layout(root=str(tmp_path / "p"), data=str(tmp_path / "d"), etc=str(tmp_path / "e"))
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")

    class R:
        returncode = 1
        stdout, stderr = "", "download failed"

    assert nu.ensure_browsers(venv, layout, lambda *a, **k: R()).startswith("error:")
