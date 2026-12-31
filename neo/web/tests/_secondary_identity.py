"""Shared fixture: one account-pinned secondary Google identity, configured
the way an org configures it (org setting + an integrations row), so tests
never depend on any real deployment's personal account."""
import dataclasses

SLUG = "google_example_personal"
ACCOUNT = "alex.personal@example.com"
TOKEN_FILE = "oauth_tokens_gmail_example_personal.json"
FLAG_FILE = "example_personal_enabled.flag"


class _RegistryWithExample:
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get_integration(self, slug, *a, **kw):
        if slug == SLUG:
            base = self._real.get_integration("google_youtube")
            return dataclasses.replace(
                base, slug=SLUG, display_name="Google (example personal)",
                token_file=TOKEN_FILE, flag_file=FLAG_FILE,
                start_route=f"/auth/google/connect/{SLUG}",
            )
        return self._real.get_integration(slug, *a, **kw)

    def enable(self, integ, user=None):
        # connections.flag_path resolves by slug through the REAL registry,
        # which has never heard of SLUG; a flat flag is the org-slot shape.
        if integ.slug == SLUG:
            (self._real.creds_dir() / FLAG_FILE).touch()
            return None
        return self._real.enable(integ, user)


def install(monkeypatch, auth_routes):
    """Make SLUG a live connect target for the duration of one test."""
    real = auth_routes._integrations_registry()
    monkeypatch.setattr(
        auth_routes, "_secondary_google_targets",
        lambda: {SLUG: {"scopes": list(auth_routes._SECONDARY_DEFAULT_SCOPES),
                        "expected_account": ACCOUNT}},
    )
    monkeypatch.setattr(auth_routes, "_integrations_registry",
                        lambda: _RegistryWithExample(real))
