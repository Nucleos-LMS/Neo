"""An address longer than a file name may be is a 404, not a server error."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from neo.web.routes.legacy_static import LegacyStaticRedirectMiddleware
from neo.web.static_files import MultiStaticFiles, static_roots


@pytest.mark.parametrize("path", ["desktop/" + "a" * 300, "a" * 3000, "b/" * 2500 + "c"])
def test_a_very_long_address_is_not_found(path):
    app = FastAPI()
    app.add_middleware(LegacyStaticRedirectMiddleware)
    app.mount("/static", MultiStaticFiles(directories=static_roots(), html=True))
    assert TestClient(app).get("/static/" + path).status_code == 404
