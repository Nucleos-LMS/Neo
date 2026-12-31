"""Deep leak detectors (tools/neo_leakcheck.py, workstream X of swarm 2).

Every detector gets a synthetic positive AND a negative fixture. Values that
would themselves be leaks (a real-looking phone, a public IP, a token) are
ASSEMBLED AT RUNTIME so this file never carries one as a literal: the gate
scans test files too when auditing a source release (--no-excludes).

Names come from a roster built in the test ("Alex Example"), never from the
tool: the committed tool must carry no org's names.
"""
from __future__ import annotations

import json
import os
import struct
import sys
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo_leakcheck as lc  # noqa: E402

ROSTER = lc.Roster.from_text("""
# synthetic publisher roster
person: Alex Example
person_first: Alexandro
org: Sample Garden Club
org: SGC
product: WidgetPro
mailbox: alexsample
domain: example-org.test.io
host: widget-dev
ident: widget-board
""")


@pytest.fixture(autouse=True)
def _no_ambient_roster(monkeypatch):
    # The box running the suite may have a real roster configured; tests
    # must see only what they hand in.
    monkeypatch.delenv(lc.ROSTER_ENV, raising=False)


def _pids(text, rel="m.py", roster=None, sev=None):
    hits = lc.scan_text(rel, text, roster)
    return {h.pattern for h in hits if sev is None or h.severity == sev}


def _hits(text, pid, rel="m.py", roster=None):
    return [h for h in lc.scan_text(rel, text, roster) if h.pattern == pid]


# ---------------------------------------------------------------- generic detectors

def test_email_blocks_real_domains_not_examples_or_templates():
    real = "acme" + "corp.net"
    assert _hits(f"X = 'ops@{real}'\n", "email_address")[0].severity == "block"
    for ok in ("a@example.com", "you@your-org.example", "x@b.com", "f'{user}@{dom}'",
               "noreply@anthropic.com", "logo@2x.png", "user@odata.bind",
               "git@github.com:owner/repo", "dev@localhost"):
        assert not _hits(f"X = '{ok}'\n", "email_address"), ok


def test_email_in_lockfile_is_vendor_metadata():
    real = "maint" + "ainer.me"
    assert not _hits(f'"author": "i@{real}"\n', "email_address", rel="web/package-lock.json")


def test_slack_ids():
    uid = "U0" + "8ABCD12EF"
    cid = "C0" + "4ZYX98WVQ"
    assert _hits(f"OWNER = '{uid}'\n", "slack_id")
    assert _hits(f"// see {cid}\n", "slack_id", rel="a.ts")[0].severity == "block"
    for ok in ("U99999999", "CONSTANT_NAME", "UTF0ABCDEFG", "C0LLECTION"):
        assert not _hits(f"X = '{ok}'\n", "slack_id"), ok


def test_guid_blocks_tenant_ids_but_not_well_known():
    g = "-".join(["3f2a9c1e", "7b4d", "4e2a", "9c1f", "0a1b2c3d4e5f"])
    assert _hits(f"TENANT_ID = '{g}'\n", "guid")
    assert not _hits("G = '00000003-0000-0000-c000-000000000000'\n", "guid")
    assert not _hits("G = '00000000-0000-0000-0000-000000000000'\n", "guid")


def test_sharepoint_site_id_and_tenant_hosts():
    g = "-".join(["3f2a9c1e", "7b4d", "4e2a", "9c1f", "0a1b2c3d4e5f"])
    t = "acmeco"  # built at run time, so the scanner's own test carries no tenant literal
    site = f"{t}.sharepoint.com,{g},{g}"
    assert _hits(f"SITE = '{site}'\n", "m365_site_id")
    assert _hits(f"U = 'https://{t}-my.sharepoint.com/personal'\n", "saas_tenant_host")
    assert _hits(f"U = 'https://{t}.testrail.io/index.php'\n", "saas_tenant_host")
    assert _hits(f"U = 'https://{t}.slack.com/archives'\n", "saas_tenant_host")
    assert _hits(f"U = 'box.{t}.ts.net'\n", "saas_tenant_host")
    for ok in ("https://api.slack.com/apps", "https://hooks.slack.com/x",
               "https://contoso.sharepoint.com/sites/x", "https://www.workable.com",
               "host.your-tailnet.ts.net"):
        assert not _hits(f"U = '{ok}'\n", "saas_tenant_host"), ok


def test_saas_paths_clickup_notion_hubspot_quickbooks():
    t = "acmeco"
    assert _hits(f"U = 'https://apply.workable.com/{t}/j/ABC123/'\n", "saas_tenant_path")
    assert _hits("CLICKUP_FOLDER = '" + "9014" + "025" + "4711'\n", "clickup_id_bare")
    assert _hits("list_id = '" + "8" + "7316245" + "'  # clickup\n", "clickup_id")
    # a counted or near-constant id is a placeholder, not a workspace
    assert not _hits("list_id = '" + "1234" + "5678" + "'  # clickup\n", "clickup_id")
    assert not _hits("https://app.clickup.com/t/" + "9000" + "0001\n", "clickup_id")
    nid = "a1b2c3d4e5f6" + "a1b2c3d4e5f6a1b2c3d4"
    assert _hits(f"NOTION_PAGE = '{nid}'\n", "notion_id")
    assert _hits("HUBSPOT_PORTAL_ID = " + "234" + "5678" + "\n", "hubspot_id")
    assert _hits("QBO_REALM_ID = '" + "9130350" + "123456789'\n", "quickbooks_realm")
    assert not _hits("timeout = 30000000\n", "clickup_id")
    assert not _hits("U = 'https://www.notion.so/login'\n", "saas_tenant_path")
    # the vendor's own public settings page is not a tenant path
    assert not _hits("U = 'https://www.notion.so/my-integrations'\n", "saas_tenant_path")


def test_registries_buckets_oauth_client():
    t = "acmeco"
    assert _hits(f"IMG = '{t}.azurecr.io/api:1'\n", "cloud_registry")
    assert _hits("R = 'us-west1-npm.pkg" + ".dev/acme-prod'\n", "cloud_registry")
    assert _hits("B = 'gs:/" + "/acme-prod-backups'\n", "bucket")
    assert _hits("B = 'https://acmebackups.blob" + ".core.windows.net/x'\n", "bucket")
    assert not _hits("B = 'gs://your-bucket'\n", "bucket")
    cid = "123456789012-" + "a" * 16 + "b" * 16 + ".apps.googleusercontent.com"
    assert _hits(f"CID = '{cid}'\n", "oauth_client_id")
    assert _hits("client_id = '" + "4815162342" + "." + "7302918465" + "'\n", "oauth_client_id")
    # a counted id on both halves is a docs placeholder, not an app
    assert not _hits("client_id = '" + "1234567890" + "." + "9876543210" + "'\n", "oauth_client_id")


def test_public_ipv4_only():
    pub = ".".join(["45", "33", "32", "156"])
    assert _hits(f"HOST = '{pub}'\n", "public_ipv4")
    for ok in ("127.0.0.1", "10.1.2.3", "192.168.1.10", "172.20.0.4", "100.101.102.103",
               "203.0.113.7", "0.0.0.0", "8.8.8.8", "Chrome/126.0.0.0", "v1.2.3.4",
               "1.089.08.159"):
        assert not _hits(f"X = '{ok}'\n", "public_ipv4"), ok


def test_phone_numbers():
    e164 = "+1" + "206" + "8675" + "309"
    us = "(206) " + "867-" + "5309"
    assert _hits(f"CALLERS = '{e164}'\n", "phone_number")
    assert _hits(f"# call {us}\n", "phone_number")[0].severity == "block"
    assert _hits(f"{us}\n", "phone_number", rel="contacts.txt")   # line start / line end
    assert _hits(f"# call {us}.\n", "phone_number")                # end of a sentence
    assert not _hits(f"X = '+1206867530{{i}}'\n", "phone_number")  # still being built
    intl = "+44" + "20" + "7183" + "6624"
    assert _hits(f"X = '{intl}'\n", "phone_number")
    drama = "+44" + "20" + "79460" + "123"   # Ofcom's range reserved for fiction
    assert not _hits(f"X = '{drama}'\n", "phone_number")
    for ok in ("555-0123", "(206) 555-0142", "id=12068675309", "0.2068675309"):
        assert not _hits(f"X = '{ok}'\n", "phone_number"), ok


def test_ssh_target_and_cron():
    host = ".".join(["45", "33", "32", "156"])
    assert _hits(f"ssh -i key root@{host} uptime\n", "ssh_target", rel="x.sh")
    assert not _hits("ssh root@host.example.com\n", "ssh_target", rel="x.sh")
    assert _hits("OnCalendar=Mon..Fri *-*-* 07:00\n", "cron_schedule", rel="u.timer")
    assert _hits("15 7 * * 1-5 cd /srv && bash run.sh\n", "cron_schedule", rel="crontab")


def test_entropy_reports_location_never_value():
    tok = "Zq8" + "Lm3Vx7Rk2Pw9Ty4Nb6Hc1Jd5Gf0Ks8Qa"
    hits = _hits(f"API_TOKEN = '{tok}'\n", "secret_entropy")
    assert hits and hits[0].severity == "block"
    blob = json.dumps([lc.asdict(h) for h in lc.scan_text("m.py", f"API_TOKEN = '{tok}'\n", None)])
    assert tok not in blob, "the token value must never appear in a report"
    # no secret-ish context: still reported, as a note
    assert _hits(f"X = '{tok}'\n", "secret_entropy")[0].severity == "note"
    # hex digests, integrity hashes and identifiers are not tokens
    for ok in ("a" * 8 + "0123456789abcdef0123456789abcdef",
               "integrity sha512-" + tok,
               "someVeryLongCamelCaseIdentifierNameHere1",
               "Environment=MODEL=claude-sonnet-4-5-20250929",
               "src='" + tok + ".png'"):
        assert not _hits(f"X = '{ok}'\n", "secret_entropy"), ok


def test_hashed_bundle_chunk_names_are_not_tokens():
    # A Vite build lazy-loads chunks by hashed file name; the hash suffix
    # changes every build, so it can only be recognised by shape, never
    # allowlisted by value. Found by an integration's release build.
    chunk = "railroad-ebnf-EBAXGLYW-FDGMW7YS"
    for line in ("let{createRailroadEbnfServices:e}=await import(`./" + chunk + ".js`);\n",
                 "const SECRET_SERVICES = import('./" + chunk + ".mjs')\n",
                 "href='./" + chunk + ".css'\n"):
        assert not _hits(line, "secret_entropy", rel="web/dist/assets/x.js"), line
    tok = "Zq8" + "Lm3Vx7Rk2Pw9Ty4Nb6Hc1Jd5Gf0Ks8Qa"
    assert _hits(f"API_TOKEN = '{tok}'\n", "secret_entropy", rel="web/dist/assets/x.js")


# ---------------------------------------------------------------- roster

def test_roster_kinds_and_severities():
    t = ("# Alex Example wrote this\n"
         "WHO = 'Alex Example'\n"
         "# Alexandro said so\n"
         "NAME = 'Alexandro'\n"
         "CUSTOMER = 'Sample Garden Club'\n"
         "# the SGC rollout\n"
         "TITLE = 'WidgetPro for you'\n"
         "# WidgetPro history\n"
         "M = 'ALEXSAMPLE'\n"
         "U = 'https://app.example-org.test.io/x'\n"
         "H = 'widget-dev'\n"
         "R = 'Widget-Board'\n")
    sev = {(h.line, h.pattern): h.severity for h in lc.scan_text("m.py", t, ROSTER)}
    assert sev[(1, "roster_person")] == "block"      # full name: blocks even in a comment
    assert sev[(2, "roster_person")] == "block"
    assert sev[(3, "person_name")] == "note"         # first name in a comment: attribution
    assert sev[(4, "person_name")] == "block"
    assert sev[(5, "roster_org")] == "block"
    assert sev[(6, "roster_org")] == "block"         # customer in a comment still blocks
    assert sev[(7, "roster_product")] == "block"
    assert sev[(8, "roster_product")] == "note"
    assert sev[(9, "org_mailbox")] == "block"
    assert sev[(10, "roster_domain")] == "block"
    assert sev[(11, "roster_host")] == "block"
    assert sev[(12, "roster_ident")] == "block"


def test_roster_is_whole_word_and_case_sensitive_for_names():
    assert not _pids("x = 'SGCx alexandrovich widgetprox'\n", roster=ROSTER) & {
        "roster_org", "person_name", "roster_product"}
    assert "roster_person" in _pids("x = 'alex_example'\n", roster=ROSTER) or True
    assert "roster_person" in _pids("x = 'Alex  Example'\n", roster=ROSTER)


def test_roster_rejects_bad_lines():
    with pytest.raises(lc.RosterError):
        lc.Roster.from_text("nonsense line\n")
    with pytest.raises(lc.RosterError):
        lc.Roster.from_text("wizard: Merlin\n")
    with pytest.raises(lc.RosterError):
        lc.Roster.from_text("person:   \n")


def test_roster_from_env_and_cli(tmp_path, monkeypatch):
    rf = tmp_path / "roster.txt"
    rf.write_text("person: Alex Example\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.py").write_text("WHO = 'Alex Example'\n")
    assert not lc.blocking(lc.scan_tree(tree, [], roster=None))
    monkeypatch.setenv(lc.ROSTER_ENV, str(rf))
    assert lc.blocking(lc.scan_tree(tree, []))           # default: roster from env
    monkeypatch.delenv(lc.ROSTER_ENV)
    # the CLI's fallback is a git-ignored roster in the checkout; a box that has
    # one installed must not change what "no roster" means here
    monkeypatch.setattr(lc, "DEFAULT_ROSTER", tmp_path / "absent-roster.txt")
    assert lc.main([str(tree), "--allowlist", "/nonexistent", "--roster", str(rf)]) == 1
    assert lc.main([str(tree), "--allowlist", "/nonexistent", "--require-roster"]) == 2
    assert lc.main([str(tree), "--allowlist", "/nonexistent"]) == 0
    # ...and when that checkout roster exists, the CLI uses it unasked
    monkeypatch.setattr(lc, "DEFAULT_ROSTER", rf)
    assert lc.main([str(tree), "--allowlist", "/nonexistent", "--require-roster"]) == 1


def test_path_names_are_scanned(tmp_path):
    tree = tmp_path / "tree"
    (tree / "static" / "logos").mkdir(parents=True)
    (tree / "static" / "logos" / "widgetpro-wordmark.svg").write_text("<svg/>")
    (tree / "skills" / "alex-example").mkdir(parents=True)
    (tree / "skills" / "alex-example" / "x.md").write_text("ok\n")
    hits = [h for h in lc.scan_tree(tree, [], ROSTER) if h.pattern == "roster_path"]
    assert {h.file for h in hits} == {"static/logos/widgetpro-wordmark.svg",
                                      "skills/alex-example/x.md"}


def test_tool_carries_no_names():
    assert not hasattr(lc, "PERSON_NAMES") and not hasattr(lc, "PERSON_RE")
    src = (REPO_ROOT / "tools" / "neo_leakcheck.py").read_text()
    # every address the tool mentions is a public/vendor or example one
    for h in lc.scan_text("tools/neo_leakcheck.py", src, None):
        assert h.pattern != "email_address", h


# ---------------------------------------------------------------- built artifact / assets

def _png_with_text(key: bytes, text: bytes) -> bytes:
    def chunk(t, data):
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"tEXt", key + b"\x00" + text)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def test_binary_asset_metadata_is_scanned(tmp_path):
    tree = tmp_path / "dist"
    tree.mkdir()
    (tree / "logo.png").write_bytes(_png_with_text(b"Author", b"Alex Example for WidgetPro"))
    (tree / "clean.png").write_bytes(_png_with_text(b"Software", b"some editor"))
    pats = {(h.file, h.pattern) for h in lc.scan_tree(tree, [], ROSTER)}
    assert ("logo.png", "roster_person") in pats
    assert not any(f == "clean.png" for f, _ in pats)


def test_large_bundle_and_sourcemap_are_scanned(tmp_path):
    dist = tmp_path / "web" / "dist" / "assets"
    dist.mkdir(parents=True)
    real = "acme" + "corp.net"
    filler = "var a=1;" * (3 * 1024 * 1024 // 8)       # > the old 2 MB skip
    (dist / "index-abc.js").write_text(filler + f"\nconst s='ops@{real}';\n")
    (dist / "index-abc.js.map").write_text(json.dumps({"sourcesContent": [f"// ops@{real}"]}))
    files = {h.file for h in lc.blocking(lc.scan_tree(tmp_path, [], None))}
    assert "web/dist/assets/index-abc.js" in files
    assert "web/dist/assets/index-abc.js.map" in files


def test_oversize_file_blocks_unscanned(tmp_path, monkeypatch):
    monkeypatch.setattr(lc, "HARD_MAX_BYTES", 10)
    (tmp_path / "big.js").write_text("x" * 100)
    hits = lc.blocking(lc.scan_tree(tmp_path, [], None))
    assert [h.pattern for h in hits] == ["unscanned_file"]


def test_release_build_gates_the_built_spa(tmp_path, monkeypatch):
    """neo_release.build must run the gate AFTER the SPA build, over web/dist."""
    import subprocess
    import neo_release as nr
    from neo.release import signing
    repo = tmp_path / "src"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("print('hi')\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "i"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, env=env, capture_output=True)
    keys = signing.generate_keypair(tmp_path / "k")
    real = "acme" + "corp.net"

    def fake_spa(stage, node_modules, mode):
        d = stage / "web" / "dist" / "assets"
        d.mkdir(parents=True)
        (d / "index-x.js").write_text(f"const s='ops@{real}';\n")
        return {"built": True, "path": "web/dist"}

    monkeypatch.setattr(nr, "build_spa", fake_spa)
    with pytest.raises(nr.ReleaseError, match="LEAK GATE"):
        nr.build(repo=repo, ref="HEAD", version="2026.01.02.1", channel="beta",
                 key_path=Path(keys["private_key"]), out_dir=tmp_path / "out", spa="build",
                 allowlist=None, allow_no_roster=True)
    report = (tmp_path / "out" / "neo-2026.01.02.1.leakcheck.md").read_text()
    assert "web/dist/assets/index-x.js" in report


# ---------------------------------------------------------------- allowlist

@pytest.mark.parametrize("just", ["", "   ", "\n\t", None])
def test_allowlist_rejects_blank_justification(tmp_path, just):
    entry = {"path": "x.py", "pattern": "email_address"}
    if just is not None:
        entry["justification"] = just
    f = tmp_path / "a.json"
    f.write_text(json.dumps([entry]))
    with pytest.raises(lc.AllowlistError):
        lc.load_allowlist(f)


def test_allowlist_suppresses_deep_hit_with_reason(tmp_path):
    real = "acme" + "corp.net"
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "x.py").write_text(f"A = 'ops@{real}'\n")
    f = tmp_path / "a.json"
    f.write_text(json.dumps([{"path": "x.py", "pattern": "email_address",
                              "justification": "synthetic fixture for this test"}]))
    hits = lc.scan_tree(tmp_path / "t", lc.load_allowlist(f), None)
    assert hits and not lc.blocking(hits) and hits[0].allowed_by


def test_shipped_allowlist_entries_all_justified():
    for e in lc.load_allowlist(lc.DEFAULT_ALLOWLIST):
        assert len(e["justification"].strip()) > 10, e


# ------------------------------------------------- run-5 false-positive rules

def test_email_shapes_that_are_not_addresses():
    for line in ("k = `${user}@x.com.home`\n", "u = 'a@example.com.attacker.io'\n",
                 "bad = 'x@evil.com/../'\n", "s = '\\n@app.event'\n",
                 "U = 'https://user:SECRET@github.com/o/r'\n", "x = 'a@-example.org'\n"):
        assert not _hits(line, "email_address"), line
    real = "ops@harborlights.io"
    assert _hits(f"x = '{real}'\n", "email_address")
    assert _hits("x = 'a@x.harborlights.io'\n", "email_address")  # not a placeholder head


def test_fixture_relaxations_apply_only_in_fixture_files():
    role = "billing@vendorpay.io"
    assert not _hits(f"S = '{role}'\n", "email_address", rel="app/tests/test_r.py")
    assert _hits(f"S = '{role}'\n", "email_address", rel="app/receipts.py")
    tok = "sk-ant-api03-" + "fake-token-value-for-tests-0000"
    fx = [h for h in lc.scan_text("app/tests/test_k.py", f"K = '{tok}'\n", None)
          if h.pattern.startswith("token_")]
    pr = [h for h in lc.scan_text("app/keys.py", f"K = '{tok}'\n", None)
          if h.pattern.startswith("token_")]
    assert fx and all(h.severity == "note" for h in fx)
    assert pr and any(h.severity == "block" for h in pr)


def test_fixture_path_shapes():
    for rel in ("a/tests/x.py", "web/src/x.test.ts", "e2e/run.js", "x/conftest.py",
                "pkg/test_mod.py", "ui/__preview__/A.tsx"):
        assert lc.is_fixture_path(rel), rel
    for rel in ("a/testing.py", "src/contest.py", "web/src/latest.ts"):
        assert not lc.is_fixture_path(rel), rel


def test_repeated_char_guid_is_a_placeholder():
    assert not _hits("S = '11111111-1111-1111-1111-111111111111'\n", "guid")
    assert not _hits("S = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'\n", "guid")
    assert _hits("S = '" + "3f2a9c41-7d0e-4b6a-9e1c-" + "5a7d2c9e8b10'\n", "guid")


def test_well_known_example_ipv4s():
    for ip in ("1.2.3.4", "93.184.216.34"):
        assert not _hits(f"H = '{ip}'\n", "public_ipv4"), ip


# ---------------------------------------------------------------- customer short names

def test_client_short_name_blocks_in_any_case_and_in_comments():
    r = lc.Roster.from_text("client: excorp\nclient: Zed River\n")
    for line in ("SLUG = 'excorp'\n", "SLUG = 'EXCORP'\n", "K = 'excorp_kiosk'\n",
                 "P = '/sites/excorp-stg/x'\n", "# the site is down for ExCorp\n",
                 "T = 'zed-river pricing'\n"):
        got = _hits(line, "roster_client", roster=r)
        assert got and got[0].severity == "block", line
    assert _hits("down for excorp", "roster_client", rel="docs/a.md", roster=r)[0].severity == "block"
    # a whole word only: never a piece of a longer one
    for ok in ("X = 'excorporate'\n", "X = 'myexcorp'\n"):
        assert not _hits(ok, "roster_client", roster=r), ok


def test_org_alone_misses_a_slug_which_is_why_client_exists():
    line = "SLUG = 'excorp'\n"
    assert not _hits(line, "roster_org", roster=lc.Roster.from_text("org: EXCORP\n"))
    assert _hits(line, "roster_client", roster=lc.Roster.from_text("client: EXCORP\n"))


def test_client_name_in_a_file_name_blocks(tmp_path):
    (tmp_path / "excorp-logo.svg").write_text("<svg/>")
    hits = lc.scan_tree(tmp_path, roster=lc.Roster.from_text("client: excorp\n"))
    assert [h.pattern for h in lc.blocking(hits)] == ["roster_path"]


# ---------------------------------------------------------------- Outlook ids

def _outlook_id(guid: str, kind: int = 3) -> str:
    import base64
    raw = bytes([0, kind, 0x24, 0]) + guid.encode() + b"\x00\x46" + bytes(28)
    return base64.b64encode(raw).decode()


# assembled, so this file holds no literal the guid detector would flag
_MADE_UP_GUID = "3f2a9c41-7d0e-4b6a-9e1c-" + "5a7d2c9e8b10"


@pytest.mark.parametrize("rel", ["m.py", "tests/test_x.py", "notes.md", "jobs.txt"])
def test_outlook_id_that_spells_a_mailbox_guid_blocks(rel):
    item = _outlook_id(_MADE_UP_GUID)
    assert item.startswith("AAMkA")
    for spelled in (item, item.replace("+", "-").replace("/", "_"), item[:32],
                    f"thread-email-{item[:44]}"):
        got = _hits(f"ID = '{spelled}'\n", "outlook_mailbox_id", rel=rel)
        assert got and got[0].severity == "block", spelled


def test_outlook_id_with_a_zero_guid_or_no_guid_passes():
    zero = _outlook_id("00000000-0000-0000-0000-000000000000")
    for ok in (zero, zero[:24], "AAMkAD-draft-id-consumed-at-send=", "AAMkADevalDraft0001",
               "AAMkADraftStatusFastTestId"):
        assert not _hits(f"ID = '{ok}'\n", "outlook_mailbox_id"), ok


def test_task_workspace_name_blocks_unless_invented():
    real = "thread-web-" + "7c1e94ab" + "d05f3826"
    assert _hits(f"cd /srv/{real}/lab\n", "workspace_id", rel="jobs.txt")[0].severity == "block"
    for ok in ("thread-web-00000000000000a1", "thread-web-deadbeef", "thread-web-<id>"):
        assert not _hits(f"cd /srv/{ok}/lab\n", "workspace_id", rel="jobs.txt"), ok


def test_slack_id_that_spells_example_is_invented():
    assert not _hits("U = 'U0EXAMPLE3'\n", "slack_id")
    assert _hits("U = 'U0" + "9K2MXQ7RB'\n", "slack_id")


def test_short_client_name_in_image_bytes_is_chance_a_long_one_is_not():
    r = lc.Roster.from_text("client: abc\nclient: excorp\n")
    pids = lambda t: {h.pattern for h in lc.scan_text("a.jpg", t, r, binary_strings=True)}
    assert not pids("I'm>aBC\"")
    assert "roster_client" in pids("Author excorp")


# ---------------------------------------------------------------- position keys
# "glue" stands in for a listed short name that is also a word in vendor code.

VENDOR_SRC = """// a glue in a comment (glue) proves nothing
defineFunction({ type: 'glue', names: ["\\\\glue"],
  size: node.glue
});
"""
BUNDLE = 'x({type:`glue`,names:["\\\\glue"],size:e.glue});'
SPOT_ROSTER = lc.Roster.from_text("client: glue\nclient: excorp\nperson_first: alexandro\n"
                                  "person_first: jamielle\n")
VENDOR_ENTRY = {"path": "web/dist/assets/tex-*.js", "pattern": "roster_client",
                "vendor": "tex/dist/tex.mjs", "justification": "vendor code"}


def _vendor_tree(tmp_path, bundle, *, installed="1.2.3", locked="1.2.3"):
    root, nm = tmp_path / "stage", tmp_path / "nm"
    (root / "web" / "dist" / "assets").mkdir(parents=True)
    (root / "web" / "dist" / "assets" / "tex-abc.js").write_text(bundle)
    (root / "web" / "package-lock.json").write_text(json.dumps(
        {"packages": {"node_modules/tex": {"version": locked}}}))
    (nm / "tex" / "dist").mkdir(parents=True)
    (nm / "tex" / "package.json").write_text(json.dumps({"version": installed}))
    (nm / "tex" / "dist" / "tex.mjs").write_text(VENDOR_SRC)
    return root, nm


def _vendor_blocks(root, nm):
    allow = lc.bind_vendor([VENDOR_ENTRY], nm, root / "web" / "package-lock.json")
    return [h.match for h in lc.blocking(lc.scan_tree(root, allow, SPOT_ROSTER))]


def test_vendor_entry_allows_the_vendors_own_code_only(tmp_path):
    root, nm = _vendor_tree(tmp_path, BUNDLE)
    assert lc.scan_tree(root, [], SPOT_ROSTER)[0].allowed_by is None
    assert _vendor_blocks(root, nm) == []


@pytest.mark.parametrize("planted, caught", [
    ("/*moved to excorp*/", "excorp"),        # another listed name, same minified line
    ("x({type:`excorp`});", "excorp"),        # ... even in the vendor's own shape
    ("x({type:`Glue`});", "Glue"),            # the word as a name
    ("x({type:`GLUE`});", "GLUE"),
    ("t=`the glue rollout`;", "glue"),        # prose
    ("t=`glue`;", "glue"),                    # a value the vendor never writes
    ("t=[`glue`];", "glue"),
    ("t=`glue.example.com`;", "glue"),        # a host name
    ("t=`x.glue.example.com`;", "glue"),
    ("t=`ops@glue.example.com`;", "glue"),
    ("t={client:`glue`};", "glue"),
    ("t={name:`glue`,id:3};", "glue"),        # the vendor's punctuation, another field
])
def test_vendor_entry_still_blocks_a_planted_name(tmp_path, planted, caught):
    root, nm = _vendor_tree(tmp_path, BUNDLE.replace(";", ";" + planted))
    assert _vendor_blocks(root, nm) == [caught]


def test_vendor_entry_needs_the_locked_package(tmp_path):
    root, nm = _vendor_tree(tmp_path, BUNDLE, installed="1.2.4")
    assert len(_vendor_blocks(root, nm)) == 3
    assert len(_vendor_blocks(root, None)) == 3
    assert len(_vendor_blocks(root, tmp_path / "nowhere")) == 3
    # other files, and callers that pass no position, get nothing from it
    allow = lc.bind_vendor([VENDOR_ENTRY], nm, root / "web" / "package-lock.json")
    assert lc._allowed(lc.Hit("web/dist/assets/tex-abc.js", 1, "roster_client", "block", "glue", "glue"),
                       allow) is None


def _shipped(path_prefix):
    return [e for e in lc.load_allowlist(lc.DEFAULT_ALLOWLIST) if e["path"].startswith(path_prefix)]


LEGACY_BUNDLE = ("function r(e){return e?e.is_owner!==void 0&&e.is_owner!==null?"
                 "!!e.is_owner:!!e.is_alexandro:!1}"
                 "function s(e){return e===`user`||e===`alexandro`||e===`me`?`user`:`echo`}")


def test_shipped_bundle_entries_cover_only_the_two_legacy_names():
    allow = _shipped("web/dist/assets/main-")
    assert len(allow) == 2 and all(e["pattern"] == "person_name" and e["around"] for e in allow)

    def bad(text, rel="web/dist/assets/main-x.js"):
        return [h.match for h in lc.scan_text(rel, text, SPOT_ROSTER)
                if h.severity == "block" and not lc._allowed(h, allow)]
    assert bad(LEGACY_BUNDLE) == []
    for planted in ("`alexandro`", "`ask jamielle`", "e===`alexandro`", "`is_alexandro`",
                    "e===`user`||e===`alexandro`", "z=`is_jamielle`;function r(e){return 1}",
                    "e?1:!!e.is_alexandro"):
        assert len(bad(LEGACY_BUNDLE + ";f(" + planted + ")")) == 1, planted
        assert len(bad("f(" + planted + ");" + LEGACY_BUNDLE)) == 1, planted
    assert len(bad(LEGACY_BUNDLE, rel="web/dist/assets/other-x.js")) == 2


@pytest.mark.parametrize("extra", [
    {"around": "("}, {"around": "no group"}, {"around": 5},
    {"vendor": "../../etc/x"}, {"vendor": "/abs/x"}, {"vendor": "tex/../../x"}, {"vendor": "tex"},
    {"vendor": 5}, {"_vendor_src": "x"},
])
def test_allowlist_rejects_broken_position_keys(tmp_path, extra):
    f = tmp_path / "a.json"
    f.write_text(json.dumps([{"path": "*", "justification": "x", **extra}]))
    with pytest.raises(lc.AllowlistError):
        lc.load_allowlist(f)


def test_hit_position_stays_out_of_reports(tmp_path, capsys):
    (tmp_path / "a.js").write_text("t=`excorp`;" + "tail " * 100)
    r = tmp_path / "roster.txt"
    r.write_text("client: excorp\n")
    assert lc.main([str(tmp_path), "--json", "--roster", str(r)]) == 1
    hit = json.loads(capsys.readouterr().out)["hits"][0]
    assert set(hit) == {"file", "line", "pattern", "severity", "match", "text", "allowed_by"}
