#!/usr/bin/env python3
"""Install Neo from a source checkout, with no invite and no publisher.

    sudo python3 neo/install/source_install.py --admin-email you@yourcompany.com \\
         [--domain neo.example.com] [--env staging] [--keydir DIR] [--plan] \\
         [-- <extra install.sh flags>]

For a self-hoster who cloned the repository onto the server that will run
Neo. It does what docs/SELF-HOST.md does by hand: make a signing key for THIS
server (once), build a release from this tree, verify it, and hand it to
install.sh with --artifact and --pubkey.

WHAT THIS IS NOT. The release is signed with a key generated on this machine.
That proves the package was not altered between the build and the install.
It does NOT prove who wrote the code: nobody else vouches for it. So this
script says so (banner and `install-provenance.json` next to neo.env), never
presents the result as a publisher-verified package, and changes nothing about
install.sh's signature checks: install.sh still verifies the artifact against
the pinned key before it runs anything from it, and still refuses to replace a
different pinned key. A server that was installed from a publisher's invite or
open channel already trusts that publisher's key, so this script refuses
there instead of re-keying it.

`--env` defaults to `prod` here: a self-hoster's server is a real one, and Neo
only sends mail when it is `prod` (install.sh on its own still defaults to
`staging`). Use `--env staging` for a test copy that must never send. The value
is written once, on the first install; a re-run never changes it.

WHAT IS TRUSTED. This runs the checkout's code as root: the build, its npm
packages and install.sh itself. So root trusts whoever can write in the
checkout. It refuses a checkout that Neo's own user can change, itself or
through a folder above it; keep it in root's or your own home folder.

`--plan` prints what would run and exits; it needs no root and changes nothing.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

TREE = Path(__file__).resolve().parents[2]
VERSION_RE = re.compile(r"^(\d{4}\.\d{2}\.\d{2})\.(\d+)$")
# Flags that belong to the invited / managed path. Mixing them in would make
# the provenance statement false, so they are refused outright.
REFUSED = {
    "--invite": "an invite belongs to the managed path (install.sh from a publisher)",
    "--invite-file": "an invite belongs to the managed path (install.sh from a publisher)",
    "--feed": "a feed belongs to the managed path (install.sh from a publisher)",
    "--artifact": "this script builds its own artifact",
    "--pubkey": "this script uses the key it generated for this server",
}
BANNER = """\
SOURCE INSTALL: this server will run the code in
  {tree}{sha}
built here and signed with a key generated on this server (fingerprint {fp}).
The signature only proves the package was not changed between this build and
the install. It is NOT a publisher-verified release: nobody else vouches for
this code. Read it before you trust it. Updates: pull new source, run this
script again (it refuses a version older than the one installed).
"""


class SourceInstallError(Exception):
    pass


def next_source_version(installed: list[str], today: str) -> str:
    """YYYY.MM.DD.N higher than everything already installed.

    `today` is YYYY.MM.DD. If a release dated later than today is installed
    (clock moved back), keep counting on that date so the updater's downgrade
    refusal never trips."""
    best = None
    for v in installed:
        m = VERSION_RE.match(v)
        if m:
            key = (m.group(1), int(m.group(2)))
            if best is None or key > best:
                best = key
    day, n = (today, 0)
    if best is not None and best[0] >= today:
        day, n = best
    return f"{day}.{n + 1}"


def installed_versions(prefix: Path) -> list[str]:
    rel = prefix / "releases"
    return sorted(p.name for p in rel.iterdir()) if rel.is_dir() else []


def node_major(out: str) -> int | None:
    m = re.match(r"v?(\d+)\.", out.strip())
    return int(m.group(1)) if m else None


def preflight(tree: Path, which=shutil.which, run=subprocess.run) -> list[str]:
    """Problems that stop the build, each with the command that fixes it."""
    problems = []
    if not (tree / "tools" / "neo_release.py").exists() or not (tree / "web" / "package.json").exists():
        problems.append(f"{tree} is not a Neo source tree (no tools/neo_release.py or web/package.json)")
    if not which("node") or not which("npm"):
        problems.append("Node.js 20+ is missing. Install it:\n"
                        "    curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -\n"
                        "    sudo apt-get install -y nodejs zstd")
    else:
        major = node_major(run(["node", "--version"], capture_output=True, text=True).stdout)
        if major is None or major < 20:
            problems.append(f"Node.js {major or '?'} is too old, Neo's web app needs 20 or newer "
                            "(see docs/SELF-HOST.md, step 0)")
    try:
        import cryptography  # noqa: F401
    except ImportError:
        problems.append("python3-cryptography is missing: sudo apt-get install -y python3-cryptography")
    return problems


def key_dir_problem(keydir: Path, tree: Path) -> str | None:
    k = keydir.resolve()
    if k == tree or tree in k.parents:
        return f"the key directory {k} is inside the source tree; a key there is swept into the build"
    return None


def pinned_pub(etc: Path) -> Path | None:
    p = etc / "publisher.pub"
    return p if p.exists() else None


def ensure_key(keydir: Path, tree: Path, run=subprocess.run) -> dict:
    """The server's own signing key: made once, reused on every update."""
    problem = key_dir_problem(keydir, tree)
    if problem:
        raise SourceInstallError(problem)
    key, pub = keydir / "publisher.key", keydir / "publisher.pub"
    if key.exists() and pub.exists():
        if key.stat().st_mode & 0o077:
            raise SourceInstallError(f"{key} is readable by others (mode {oct(key.stat().st_mode & 0o777)}); "
                                     "chmod 600 it, or delete the key directory to start over")
        created = False
    elif key.exists() or pub.exists():
        raise SourceInstallError(f"{keydir} has half a key pair; fix or remove it by hand")
    else:
        keydir.mkdir(parents=True, exist_ok=True)
        os.chmod(keydir, 0o700)
        r = run([sys.executable, str(tree / "tools" / "neo_release.py"), "keygen", "--out", str(keydir)],
                capture_output=True, text=True)
        if r.returncode != 0:
            raise SourceInstallError(f"keygen failed: {(r.stderr or r.stdout).strip()[-300:]}")
        created = True
    sys.path.insert(0, str(tree))
    from neo.release import signing
    return {"key": key, "pub": pub, "created": created,
            "fingerprint": signing.fingerprint(pub.read_bytes())}


def git_sha(tree: Path, run=subprocess.run) -> str:
    try:
        r = run(["git", "-c", "safe.directory=*", "-C", str(tree), "rev-parse", "--short=12", "HEAD"],
                capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def provenance(tree: Path, version: str, fingerprint: str, sha: str) -> dict:
    return {
        "kind": "source",
        "version": version,
        "built_from": str(tree),
        "git_commit": sha or None,
        "signed_by": "a key generated on this server",
        "key_fingerprint": fingerprint,
        "verified_by_publisher": False,
        "note": "Signed locally: proves integrity since the build, not who wrote the code.",
        "built_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def find_artifact(work: Path, version: str) -> Path | None:
    """The built release (.tar.zst, or .tar.gz when zstd is missing), not its .sig."""
    hits = sorted(p for p in work.glob(f"neo-{version}.tar.*") if p.suffix != ".sig")
    return hits[0] if hits else None


def plan(extra: list[str], tree: Path, keydir: Path, version: str, work: Path,
         artifact: Path | None = None) -> list[list[str]]:
    """Every command, in order. The artifact name is only known after the build,
    so the verify and install steps carry a placeholder until then."""
    py = sys.executable
    art = str(artifact) if artifact else str(work / f"neo-{version}.tar.zst")
    steps = []
    # Every time: the packages of an earlier install are not those of the code just pulled.
    steps.append(["npm", "ci", "--no-audit", "--no-fund", "--prefix", str(tree / "web")])
    steps.append([py, str(tree / "tools" / "neo_release.py"), "build", "--from-dir", str(tree),
                  "--version", version, "--key", str(keydir / "publisher.key"),
                  "--spa", "build", "--out", str(work)])
    steps.append([py, str(tree / "tools" / "neo_release.py"), "verify", art,
                  "--pubkey", str(keydir / "publisher.pub")])
    steps.append(["bash", str(tree / "neo" / "install" / "install.sh"),
                  "--artifact", art, "--pubkey", str(keydir / "publisher.pub"), *extra])
    return steps


def split_args(argv: list[str]) -> tuple[list[str], list[str]]:
    """Our flags, then everything after `--` (and any install.sh flag we do not own)."""
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, []


_RESERVED_DOMAINS = ("example.com", "example.net", "example.org")
_RESERVED_TLDS = (".test", ".example", ".invalid", ".localhost")


def _reserved_email(addr: str) -> bool:
    """Same rule as neo.core.storage._is_reserved_email (RFC 2606/6761), kept
    here so the installer needs no Neo imports."""
    d = addr.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    return bool(d) and "@" in addr and (
        any(d == r or d.endswith("." + r) for r in _RESERVED_DOMAINS)
        or any(d.endswith(t) or d == t[1:] for t in _RESERVED_TLDS))


def installed_env_mode(etc: Path) -> str | None:
    """VULCAN_ENV of an existing install (only that line is looked at), else None."""
    try:
        lines = (etc / "neo.env").read_text().split("\n")
    except OSError:
        return None
    vals = [ln.split("=", 1)[1].strip().strip("'\"") for ln in lines if ln.startswith("VULCAN_ENV=")]
    return (vals[-1] or None) if vals else None


def service_user_can_write(tree: Path, etc: Path, extra: list[str], getpw=pwd.getpwnam) -> Path | None:
    """The first thing in the checkout, or folder above it, that Neo's own user
    can change: that is about to run as root."""
    user = os.environ.get("NEO_USER") or "neo"
    try:
        found = re.search(r"^NEO_USER=[\"']?([^\"'\s]+)", (etc / "neo.env").read_text(), re.M)
        user = found[1] if found else user
    except OSError:
        pass
    for i, x in enumerate(extra):
        if x == "--user" and i + 1 < len(extra):
            user = extra[i + 1]
        elif x.startswith("--user="):
            user = x.split("=", 1)[1]
    try:
        pw = getpw(user)
    except KeyError:
        return None  # first install: the user does not exist yet
    groups = set(os.getgrouplist(user, pw.pw_gid))

    def theirs(p: Path, *, above: bool = False) -> bool:
        try:
            st = p.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or (above and st.st_mode & stat.S_ISVTX and st.st_uid != pw.pw_uid):
            return False
        return (st.st_uid == pw.pw_uid or bool(st.st_mode & 0o002)
                or bool(st.st_mode & 0o020 and st.st_gid in groups))
    tree = tree.resolve()
    for d in tree.parents:
        if theirs(d, above=True):
            return d
    for base, _dirs, files in os.walk(tree):
        for p in (Path(base), *(Path(base, f) for f in files)):
            if theirs(p):
                return p
    return None


def main(argv: list[str] | None = None, *, run=subprocess.run, tree: Path = TREE,
         today: str | None = None, out=sys.stdout, euid: int | None = None,
         workroot: str = "/var/tmp") -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ours, extra = split_args(argv)
    ap = argparse.ArgumentParser(prog="source_install", description=__doc__.split("\n\n")[0])
    ap.add_argument("--admin-email")
    ap.add_argument("--domain")
    ap.add_argument("--env", choices=("staging", "prod"),
                    help="prod (default): Neo may send mail once NEO_SMTP_URL is set. "
                         "staging: a test copy, all outbound mail is held")
    ap.add_argument("--keydir", help="where this server's signing key lives (default: <etc>/source-signing)")
    ap.add_argument("--etc", default=os.environ.get("NEO_ETC", "/etc/neo"))  # install-path-ok: installer default
    ap.add_argument("--prefix", default=os.environ.get("NEO_PREFIX", "/opt/neo"))  # install-path-ok: installer default
    ap.add_argument("--yes", "-y", action="store_true")
    ap.add_argument("--plan", action="store_true", help="print the steps and exit (no root, no changes)")
    a, unknown = ap.parse_known_args(ours)
    extra = unknown + extra
    for f in [x for x in extra if x.split("=")[0] in REFUSED]:
        print(f"source_install: {f.split('=')[0]} is not allowed here: {REFUSED[f.split('=')[0]]}", file=out)
        return 2
    if a.admin_email and _reserved_email(a.admin_email):
        print(f"source_install: {a.admin_email} is a reserved example address (example.com, *.test ...). "
              "Neo refuses to make it the owner, and the setup page would only fail at the last step. "
              "Use your real address.", file=out)
        return 2
    etc, prefix = Path(a.etc), Path(a.prefix)
    keydir = Path(a.keydir) if a.keydir else etc / "source-signing"
    # install.sh's own default is staging, which silently holds all mail.
    # An --env given after `--` is the operator's choice: leave it alone.
    env_mode = a.env or (None if any(x.split("=")[0] == "--env" for x in extra) else "prod")
    kept = installed_env_mode(etc)
    if kept and kept != "prod" and env_mode == "prod":
        print(f"source_install: this server is already installed as '{kept}', and a re-run does not "
              f"change that, so outbound mail stays held. To let it send mail, set VULCAN_ENV=prod "
              f"in {etc / 'neo.env'} and restart Neo.", file=out)
    for flag, val in (("--admin-email", a.admin_email), ("--domain", a.domain), ("--env", env_mode)):
        if val:
            extra += [flag, val]
    if a.yes:
        extra.append("--yes")
    if not a.plan and (os.geteuid() if euid is None else euid) != 0:
        print("source_install: run as root (sudo python3 neo/install/source_install.py ...), "
              "or add --plan to see the steps without root", file=out)
        return 1
    theirs = service_user_can_write(tree, etc, extra)
    if theirs is not None and not a.plan:
        print(f"source_install: {theirs} can be changed by the user Neo runs as, and it is about to run "
              "as root. Clone the repository again into root's or your own home folder and run "
              "it from there.", file=out)
        return 1
    problems = preflight(tree)
    if problems and not a.plan:
        print("source_install: fix this first:\n  - " + "\n  - ".join(problems), file=out)
        return 1
    day = today or _dt.datetime.now(_dt.timezone.utc).strftime("%Y.%m.%d")
    version = next_source_version(installed_versions(prefix), day)
    work = Path(tempfile.mkdtemp(prefix="neo-source-install-", dir=workroot)) if not a.plan else Path(workroot) / "neo-source-install-PLAN"
    try:
        if a.plan:
            fp = "(made on first run)"
            for s in plan(extra, tree, keydir, version, work):
                print("would run: " + " ".join(s), file=out)
            print(BANNER.format(tree=tree, sha="", fp=fp), file=out)
            return 0
        key = ensure_key(keydir, tree, run=run)
        pinned = pinned_pub(etc)
        if pinned is not None and pinned.read_bytes() != key["pub"].read_bytes():
            print(f"source_install: this server already trusts a different publisher key ({pinned}). "
                  "It was installed from a publisher; this script will not re-key it. "
                  "Update it from that publisher, or remove it by hand if you really mean to re-key.", file=out)
            return 1
        sha = git_sha(tree, run=run)
        print(BANNER.format(tree=tree, sha=f" (commit {sha})" if sha else " (not a git checkout)", fp=key["fingerprint"]), file=out)
        work.chmod(0o700)
        placeholder = str(work / f"neo-{version}.tar.zst")
        for s in plan(extra, tree, keydir, version, work):
            if placeholder in s:  # verify / install: use the file the build really made
                built = find_artifact(work, version)
                if built is None:
                    print("source_install: the build produced no release file", file=out)
                    return 1
                s = [str(built) if x == placeholder else x for x in s]
            r = run(s)
            if r.returncode != 0:
                print(f"source_install: step failed (exit {r.returncode}): {' '.join(s[:3])} ...", file=out)
                return r.returncode or 1
        etc.mkdir(parents=True, exist_ok=True)
        (etc / "install-provenance.json").write_text(
            json.dumps(provenance(tree, version, key["fingerprint"], sha), indent=2) + "\n")
        print("source_install: done. Provenance recorded in " + str(etc / "install-provenance.json"), file=out)
        return 0
    except SourceInstallError as e:
        print(f"source_install: {e}", file=out)
        return 1
    finally:
        if not a.plan:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
