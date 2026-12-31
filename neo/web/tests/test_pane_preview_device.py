"""The instant-open frame must not paint another computer's tab."""
from neo.web.routes.browser_session import _preview_other_device as f

MINI = {"runtime": "desktop", "device_id": "paired-0000000000000001"}


def test_auto_keeps_preview():
    assert f(MINI, "auto") is False and f(MINI, None) is False


def test_same_device_keeps_preview():
    assert f(MINI, "paired-0000000000000001") is False


def test_other_device_drops_preview():
    assert f(MINI, "paired-0000000000000002") is True


def test_server_vs_desktop():
    assert f(MINI, "vps") is True
    assert f({"runtime": "vps"}, "vps") is False
    assert f({"runtime": "vps"}, "paired-0000000000000002") is True


def test_no_tab():
    assert f(None, "paired-0000000000000002") is False
