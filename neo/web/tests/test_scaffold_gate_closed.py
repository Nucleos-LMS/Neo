"""Who may add an integration: when that cannot be told, nobody."""


def test_a_broken_role_lookup_does_not_open_the_scaffold(monkeypatch):
    from neo.core import connections, scaffold_integration
    from neo.web.routes import integrations as i
    ran = []
    monkeypatch.setattr(i, "_csrf_ok", lambda *a: True)
    monkeypatch.setattr(i, "_canonical_user", lambda r: "m@b.c")
    monkeypatch.setattr(connections, "is_primary", lambda u: 1 / 0)
    monkeypatch.setattr(scaffold_integration, "scaffold", lambda *a, **k: ran.append(a) or 1 / 0, raising=False)

    class R:
        session = {"user": {"email": "m@b.c"}}
    try:
        _call(i, R())
    finally:
        assert ran == []
    assert "primary user" in R.session["integrations_flash"]["message"]


def _call(i, request):
    import asyncio
    import inspect
    fn = next(r.endpoint for r in i.router.routes if "scaffold" in r.path and "POST" in r.methods)
    args = {n: "" for n in inspect.signature(fn).parameters if n != "request"}
    args.update({k: "Zz Test" for k in args if k == "display_name"})
    out = fn(request, **args)
    return asyncio.run(out) if inspect.isawaitable(out) else out
