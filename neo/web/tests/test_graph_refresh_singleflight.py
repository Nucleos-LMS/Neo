import json
import threading
import time

from neo.domain import ms_graph as g


def test_concurrent_refresh_hits_endpoint_once(tmp_path, monkeypatch):
    tp = tmp_path / "tok.json"
    tp.write_text(json.dumps({"access_token": "old", "refresh_token": "r1",
                              "expires_at": 0, "client_id": "c", "tenant_id": "t"}))
    posts = []

    def make():
        c = g.GraphClient(token_path=tp, flag_path=tmp_path / "flag", require_flag=False)

        def fake_http(method, url, **kw):
            posts.append(1)
            time.sleep(0.2)
            return 200, json.dumps({"access_token": "new", "refresh_token": "r2",
                                    "expires_in": 3600}), b""
        c._http_request = fake_http
        return c

    clients = [make() for _ in range(5)]
    out = []
    ts = [threading.Thread(target=lambda c=c: out.append(c._access_token())) for c in clients]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == ["new"] * 5
    assert len(posts) == 1
