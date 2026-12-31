"""The short wait is only for a machine with no Chromium at all."""
import asyncio
from pathlib import Path

import playwright

from neo.web.tests.chromium_wait import cancel_leftover_tasks, ready_wait_s


def _exe(root):
    return root / "chromium-1234" / "chrome-linux" / "chrome"


def test_an_installed_chromium_keeps_the_full_minute(tmp_path):
    exe = _exe(tmp_path)
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert ready_wait_s(str(exe)) == 60


def test_the_headless_build_alone_keeps_the_full_minute(tmp_path):
    (tmp_path / "chromium_headless_shell-1234").mkdir()
    assert ready_wait_s(str(_exe(tmp_path))) == 60


def test_not_knowing_keeps_the_full_minute():
    assert ready_wait_s(None) == 60


def test_no_chromium_at_all_does_not_wait_a_minute(tmp_path):
    (tmp_path / "firefox-1").mkdir()
    assert ready_wait_s(str(_exe(tmp_path))) <= 2
    assert ready_wait_s(str(_exe(tmp_path / "never-made"))) <= 2


def test_the_cleanup_cancels_the_tests_tasks_and_leaves_playwrights():
    """Cancelling Playwright's own reader made every later close hang, and a
    whole Chromium stayed behind after each such test."""
    def reader_in(path):
        ns = {"asyncio": asyncio}
        exec(compile("async def reader():\n    await asyncio.sleep(60)\n", path, "exec"), ns)
        return ns["reader"]()

    async def go():
        theirs = asyncio.create_task(reader_in(f"{Path(playwright.__file__).parent}/_impl/_connection.py"))
        # a checkout that happens to live under a folder of that name is still ours
        ours = asyncio.create_task(reader_in("/home/x/playwright/neo/web/reader.py"))
        await asyncio.sleep(0)
        await cancel_leftover_tasks(5)
        assert ours.cancelled() and not theirs.done()
        theirs.cancel()
    asyncio.run(go())
