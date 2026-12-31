#!/usr/bin/env python3
"""TEST-ONLY release artifact builder for exercising the installer/updater.

The real builder is tools/neo_release.py (workstream A). Its `build` refuses
while the leak gate has blocking hits, which it will until the name-removal
work lands, so the install/update/rollback machinery could not be proven at
all. This script reuses A's OWN helpers (export_tree / build_spa / write_tar /
signing — byte-identical artifact format) and skips ONLY the leak gate. The
manifest says so in "leakcheck", the default key is a throwaway, and it never
publishes to a feed: an artifact from here is for a disposable test box.

    build_test_artifact.py keygen --out DIR
    build_test_artifact.py build --ref HEAD --version 2026.11.09.1 --key DIR/test.key \
        --out DIR [--break] [--spa auto|build|skip] [--release-tool PATH]

--break makes the release fail at web startup (neo/web/__main__.py exits), so
/healthz never answers and the updater must roll back.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
BROKEN_LINE = 'raise SystemExit("NEO TEST: deliberately broken release (build_test_artifact --break)")\n'


def load_release_tool(path: str | None):
    cands = [Path(path)] if path else []
    if os.environ.get("NEO_RELEASE_TOOL"):
        cands.append(Path(os.environ["NEO_RELEASE_TOOL"]))
    cands.append(REPO / "tools" / "neo_release.py")
    for c in cands:
        if c.is_file():
            spec = importlib.util.spec_from_file_location("neo_release", c)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise SystemExit("tools/neo_release.py not found (pass --release-tool or NEO_RELEASE_TOOL)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TEST-ONLY Neo artifact builder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("--out", required=True)
    k.add_argument("--release-tool")
    b = sub.add_parser("build")
    b.add_argument("--repo", default=str(REPO))
    b.add_argument("--ref", default="HEAD")
    b.add_argument("--version", required=True)
    b.add_argument("--key", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--spa", choices=["auto", "build", "skip"], default="auto")
    b.add_argument("--node-modules")
    b.add_argument("--min-upgrade-from")
    b.add_argument("--break", dest="broken", action="store_true")
    b.add_argument("--release-tool")
    a = ap.parse_args(argv)
    nr = load_release_tool(a.release_tool)

    if a.cmd == "keygen":
        res = nr.signing.generate_keypair(a.out, name="test")
        print(json.dumps({"ok": True, "public_key": res["public_key"],
                          "fingerprint": res["fingerprint"], "note": "TEST key"}))
        return 0

    if not nr.VERSION_RE.match(a.version):
        raise SystemExit(f"version {a.version!r} must look like YYYY.MM.DD.N")
    key = nr.signing.load_private_key(a.key)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    top = f"neo-{a.version}"
    ext = ".tar.zst" if nr._have_zstd() else ".tar.gz"
    artifact = out / f"{top}{ext}"
    if artifact.exists():
        raise SystemExit(f"{artifact} exists; versions are immutable")
    with tempfile.TemporaryDirectory(prefix="neo-testbuild-") as tmp:
        stage = Path(tmp) / top
        stats = nr.export_tree(Path(a.repo), a.ref, stage)
        if a.broken:
            m = stage / "neo" / "web" / "__main__.py"
            m.write_text(BROKEN_LINE + m.read_text())
        spa = nr.build_spa(stage, Path(a.node_modules) if a.node_modules else None, a.spa)
        reqs = nr._requirements(stage)
        manifest = {
            "name": "neo", "version": a.version, "source_sha": stats["sha"],
            "source_ref": a.ref, "built_at": nr._now(), "channel": "beta",
            "min_upgrade_from": a.min_upgrade_from, "migrations": nr._migrations(stage),
            "python": reqs,
            "python_sha256": {c: nr.signing.sha256_file(stage / f) for c, f in reqs.items()},
            "spa": spa, "stable_apis": nr.STABLE_APIS,
            "changelog": "TEST ARTIFACT" + (" (deliberately broken)" if a.broken else ""),
            "builder": {"version": nr.BUILDER_VERSION, "excluded_files": stats["dropped"],
                        "tool": "neo/install/build_test_artifact.py"},
            "leakcheck": {"skipped": True,
                          "reason": "TEST ARTIFACT: leak gate bypassed; never publish"},
            "files_sha256": nr._files_sha256(stage),
        }
        (stage / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
        nr.write_tar(Path(tmp), top, artifact, stats["commit_time"])
    signed = nr.signing.sign_file(key, artifact)
    print(json.dumps({"ok": True, "artifact": str(artifact), "sig": signed["sig_path"],
                      "sha256": signed["sha256"], "version": a.version, "broken": a.broken,
                      "spa": spa, "files": len(manifest["files_sha256"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
