"""Runtime images: a kind="service" app's OWN userspace.

A service app runs under systemd in app_service's sandbox, on the HOST's
userspace. That is fine for a Node server and useless for an app whose whole
point is a binary the host does not have (for example a CLI tool the host
never installed). Installing it on the host is the wrong fix
twice over: it needs root, and it turns one org's app into an OS change for
every app on the box.

So a record may declare ``runtime_image``::

    {"distro": "ubuntu", "suite": "noble", "packages": ["jq", "curl"]}

and this module builds a root filesystem for it, which app_service hands to
systemd as ``RootDirectory=``. Every other line of the sandbox stays exactly
as it was: the same DynamicUser, IP deny, no capabilities, egress sidecar.

HOW IT IS BUILT, and why each step is the way it is:

  * base       The Ubuntu Base tarball for the suite (latest point release,
               amd64) from cdimage.ubuntu.com. ``SHA256SUMS.gpg`` is checked
               with ``gpgv`` against /usr/share/keyrings/ubuntu-archive-
               keyring.gpg (MEASURED: that keyring carries the
               "Ubuntu CD Image Automatic Signing Key (2012)" that signs it;
               ubuntu-cloudimage/master keyrings do NOT verify it), then the
               tarball's sha256 against the verified sums.
  * packages   archive.ubuntu.com <suite>, -updates, -security; main +
               universe; amd64. ``InRelease`` is verified with gpgv against
               the same keyring and ONLY the signed plaintext gpgv returns is
               parsed (anything appended outside the signature is never
               read). Packages.xz is checked against the InRelease sha256,
               each .deb against the Packages sha256 + size.
  * resolve    Depends + Pre-Depends, recursively. For each alternative group
               a choice already satisfied (by the base image or by a package
               already picked) wins; otherwise the first alternative the index
               can provide. Version constraints are not solved: the newest
               version across the three pockets is taken, which is what
               satisfies them in a consistent archive snapshot.
  * extract    ``data.tar.*`` of each .deb, parsed with python (ar + tarfile;
               zstd via the host's ``zstd`` binary since python 3.12 has no
               zstd). NO dpkg, NO apt, NO maintainer scripts: nothing from a
               package ever executes on the host. Paths are resolved with
               CHROOT semantics (an absolute symlink inside the image points
               inside the image), and a member that is absolute, contains
               ``..``, or would go through a link that climbs out of the
               rootfs is REFUSED, as is a relative symlink that climbs out.
               setuid/setgid bits are stripped; device nodes are skipped
               (PrivateDevices= supplies /dev).
  * cache      image id = sha256(canonical json of the normalised spec + the
               base tarball hash + every resolved package/version/sha256).
               Stored at <service_root>/<slug>/images/<id>/{rootfs,manifest.json};
               an identical resolution reuses the tree. The newest image for
               an UNCHANGED spec is reused WITHOUT network for MAX_AGE_S
               (7 days) so a restart never silently changes an app's
               binaries; ``refresh=True`` (or an older image) re-resolves and
               picks up security updates. Two images per slug are kept.

What does NOT happen (honest gaps, see REPORT): maintainer scripts never run,
so anything that relies on postinst (alternatives, users, ldconfig cache,
generated config) is absent; libraries outside the multiarch default search
path are not in ld.so.cache.
"""
from __future__ import annotations

import bz2
import fcntl
import gzip
import hashlib
import io
import json
import logging
import lzma
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable
from neo.core.config import env_get
from neo.core import net_reach

log = logging.getLogger("app_image")

ARCH = "amd64"
COMPONENTS = ("main", "universe")
POCKETS = ("", "-updates", "-security")
MIRROR = env_get("NEO_APP_IMAGE_MIRROR", "http://archive.ubuntu.com/ubuntu").rstrip("/")
CDIMAGE = env_get("NEO_APP_IMAGE_CDIMAGE",
                         "https://cdimage.ubuntu.com/ubuntu-base/releases").rstrip("/")
KEYRING = env_get("NEO_APP_IMAGE_KEYRING",
                         "/usr/share/keyrings/ubuntu-archive-keyring.gpg")
# suite -> the release directory its Ubuntu Base tarballs live in.
SUITES = {("ubuntu", "noble"): {"base_release": "24.04"}}
IMAGES_KEPT = 2
MAX_AGE_S = int(env_get("NEO_APP_IMAGE_MAX_AGE_S", str(7 * 86400)))
MAX_FILE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = int(env_get("NEO_APP_IMAGE_MAX_BYTES", str(1536 * 1024 * 1024)))
FETCH_TIMEOUT_S = 120

# Paths app_service binds INTO the image. They must exist as the right TYPE
# (a file bind needs a file mountpoint), and ProtectSystem=strict makes the
# root read-only before anything could create them on demand. A test pins
# these against app_service's IN_* constants so the two cannot drift.
from neo.domain.app_runner import IN_APP, _OS_HOMES  # noqa: E402
_IN = IN_APP.lstrip("/")
MOUNT_DIRS = (f"{_IN}/release", "var/lib", "var/tmp", "tmp", "run",
              "proc", "sys", "dev", *[h.lstrip("/") for h in _OS_HOMES], "etc")
MOUNT_FILES = (f"{_IN}/proxy-bootstrap.cjs", f"{_IN}/secrets-bootstrap.cjs",
               "etc/resolv.conf")
# The mountpoint layout is part of an image's identity: an image built before
# a mount moved lacks the new mountpoint, and ProtectSystem=strict means
# systemd cannot create it at start. So a layout change rebuilds every image.
MOUNT_LAYOUT = [list(MOUNT_DIRS), list(MOUNT_FILES)]

_DEB_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,62}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class ImageError(RuntimeError):
    """The image could not be built; the message says why."""


class VerificationError(ImageError):
    """A signature or checksum did not match. Never retried around."""


class UnsafeArchive(ImageError):
    """An archive member would land outside the rootfs."""


# ------------------------------------------------------------- the spec --

def normalize(ri: dict) -> dict:
    """The canonical form the image id is computed over. Raises on anything
    org_apps.validate_runtime_image would refuse — re-checked here because
    this module fetches URLs and writes trees, and must not trust that every
    caller validated."""
    if not isinstance(ri, dict):
        raise ImageError("runtime_image must be an object")
    if set(ri) - {"distro", "suite", "packages"}:
        raise ImageError(f"runtime_image: unknown fields {sorted(set(ri) - {'distro', 'suite', 'packages'})}")
    key = (ri.get("distro"), ri.get("suite"))
    if key not in SUITES:
        raise ImageError(f"unsupported runtime_image {key[0]!r}/{key[1]!r} "
                         f"(supported: {sorted(SUITES)})")
    pk = ri.get("packages")
    if not isinstance(pk, list) or not pk or len(pk) > 40:
        raise ImageError("runtime_image.packages must list 1-40 packages")
    for p in pk:
        if not isinstance(p, str) or not _DEB_NAME_RE.match(p):
            raise ImageError(f"runtime_image.packages: {p!r} is not a Debian package name")
    return {"distro": key[0], "suite": key[1], "packages": sorted(set(pk))}


# ---------------------------------------------------- debian versions --

def _order(c: str) -> int:
    if not c:
        return 0
    if c.isdigit():
        return 0
    if c.isalpha():
        return ord(c)
    if c == "~":
        return -1
    return ord(c) + 256


def _verrevcmp(a: str, b: str) -> int:
    """dpkg's verrevcmp, ported line for line."""
    i = j = 0
    while i < len(a) or j < len(b):
        first_diff = 0
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ac = _order(a[i] if i < len(a) else "")
            bc = _order(b[j] if j < len(b) else "")
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        while i < len(a) and j < len(b) and a[i].isdigit() and b[j].isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def _split_version(v: str) -> tuple[int, str, str]:
    epoch, _, rest = v.partition(":") if ":" in v else ("0", "", v)
    up, _, rev = rest.rpartition("-") if "-" in rest else (rest, "", "")
    return int(epoch or 0), up, rev


def version_cmp(a: str, b: str) -> int:
    """<0, 0, >0 like dpkg --compare-versions."""
    ea, ua, ra = _split_version(a)
    eb, ub, rb = _split_version(b)
    if ea != eb:
        return ea - eb
    return _verrevcmp(ua, ub) or _verrevcmp(ra, rb)


# ------------------------------------------------------------ deb822 --

def iter_stanzas(lines: Iterable[str]) -> Iterable[dict]:
    """Paragraphs of a Packages / status file. Only single-line values and
    their continuations; enough for every field this module reads."""
    cur: dict = {}
    last = None
    for raw in lines:
        line = raw.rstrip("\n")
        if not line.strip():
            if cur:
                yield cur
            cur, last = {}, None
            continue
        if line[0] in " \t":
            if last:
                cur[last] += "\n" + line.strip()
            continue
        k, sep, v = line.partition(":")
        if not sep:
            continue
        last = k.strip()
        cur[last] = v.strip()
    if cur:
        yield cur


def parse_relations(s: str | None) -> list[list[str]]:
    """'a (>= 1) | b:any, c' -> [['a', 'b'], ['c']] (names only)."""
    out = []
    for group in (s or "").split(","):
        alts = []
        for alt in group.split("|"):
            name = alt.strip().split(" ")[0].split("(")[0].strip()
            name = name.split(":")[0]
            if name:
                alts.append(name)
        if alts:
            out.append(alts)
    return out


@dataclass
class Pkg:
    name: str
    version: str
    filename: str
    sha256: str
    size: int
    depends: list = field(default_factory=list)
    provides: list = field(default_factory=list)
    pocket: str = ""


class Index:
    """Newest version of every package across the pockets, plus Provides."""

    def __init__(self) -> None:
        self.pkgs: dict[str, Pkg] = {}
        self.providers: dict[str, set[str]] = {}

    def add_stanzas(self, stanzas: Iterable[dict], pocket: str = "") -> None:
        for st in stanzas:
            name = st.get("Package")
            if not name or st.get("Architecture") not in (ARCH, "all"):
                continue
            sha = (st.get("SHA256") or "").lower()
            if not _SHA_RE.match(sha) or not st.get("Filename"):
                continue
            p = Pkg(name=name, version=st.get("Version", "0"), filename=st["Filename"],
                    sha256=sha, size=int(st.get("Size") or 0), pocket=pocket,
                    depends=parse_relations(st.get("Pre-Depends"))
                    + parse_relations(st.get("Depends")),
                    provides=[g[0] for g in parse_relations(st.get("Provides"))])
            old = self.pkgs.get(name)
            if old is None or version_cmp(p.version, old.version) > 0:
                self.pkgs[name] = p
        self.providers = {}
        for p in self.pkgs.values():
            for v in p.provides:
                self.providers.setdefault(v, set()).add(p.name)


def installed_from_status(text: str) -> set[str]:
    """Names (and provided names) a dpkg status file says are installed."""
    out: set[str] = set()
    for st in iter_stanzas(text.splitlines()):
        if "installed" not in (st.get("Status") or "").split():
            continue
        out.add(st.get("Package", ""))
        out.update(g[0] for g in parse_relations(st.get("Provides")))
    out.discard("")
    return out


def resolve(requested: list[str], index: Index, installed: set[str]) -> list[Pkg]:
    """Every package to unpack, in a stable order (requested first, then
    dependencies breadth-first). Raises naming what cannot be found."""
    chosen: dict[str, Pkg] = {}
    have = set(installed)

    def satisfied(name: str) -> bool:
        return name in have

    def pick(name: str) -> Pkg | None:
        if name in index.pkgs:
            return index.pkgs[name]
        prov = sorted(index.providers.get(name, ()))
        for pn in prov:                       # a provider we already have wins
            if pn in have:
                return index.pkgs[pn]
        return index.pkgs[prov[0]] if prov else None

    queue: list[str] = []
    for name in requested:
        if satisfied(name):
            continue
        if pick(name) is None:
            raise ImageError(f"package {name!r} is not in the {ARCH} main/universe index")
        queue.append(name)
    while queue:
        name = queue.pop(0)
        if satisfied(name):
            continue
        p = pick(name)
        if p is None:
            raise ImageError(f"dependency {name!r} cannot be satisfied")
        if p.name in chosen:
            have.add(name)
            continue
        chosen[p.name] = p
        have.add(p.name)
        have.add(name)
        have.update(p.provides)
        for alts in p.depends:
            if any(satisfied(a) for a in alts):
                continue
            first = next((a for a in alts if pick(a) is not None), None)
            if first is None:
                raise ImageError(f"{p.name} needs one of {alts}; none is in the index")
            queue.append(first)
    return list(chosen.values())


# ------------------------------------------------------ fetch + verify --

Fetcher = Callable[[str, Path, int], None]


def http_fetch(url: str, dest: Path, max_bytes: int = MAX_FILE_BYTES) -> None:
    """Stream ``url`` to ``dest``; refuse anything larger than max_bytes."""
    req = urllib.request.Request(url, headers={"User-Agent": "echo-app-image/1"})
    n = 0
    with net_reach.urlopen(req, timeout=FETCH_TIMEOUT_S) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            n += len(chunk)
            if n > max_bytes:
                raise ImageError(f"{url} is larger than {max_bytes} bytes")
            f.write(chunk)


class Gpgv:
    """Signature checks through the host's gpgv against ONE keyring file.

    A throwaway --homedir so nothing reads or writes ~/.gnupg, and the
    status-fd is parsed rather than trusting the exit code alone: an expired
    or revoked key must not count as good."""

    def __init__(self, keyring: str = KEYRING) -> None:
        self.keyring = keyring

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        if not Path(self.keyring).is_file():
            raise VerificationError(f"keyring {self.keyring} is missing")
        with tempfile.TemporaryDirectory(prefix="echo-gpgv-") as home:
            r = subprocess.run(["gpgv", "--homedir", home, "--status-fd", "2",
                                "--keyring", self.keyring, *args],
                               capture_output=True, timeout=60)
        st = r.stderr.decode("utf-8", "replace")
        bad = [t for t in ("BADSIG", "EXPKEYSIG", "REVKEYSIG", "ERRSIG", "NO_PUBKEY")
               if f"[GNUPG:] {t}" in st]
        if r.returncode != 0 or bad or "[GNUPG:] VALIDSIG" not in st:
            raise VerificationError(
                f"gpgv refused ({bad or 'rc=%d' % r.returncode}) with {self.keyring}: "
                + " | ".join(ln for ln in st.splitlines() if not ln.startswith("[GNUPG:]"))[:300])
        return r

    def clearsigned(self, data: bytes) -> bytes:
        """The SIGNED text of an InRelease, nothing outside the signature."""
        with tempfile.TemporaryDirectory(prefix="echo-inrel-") as d:
            p = Path(d) / "InRelease"
            p.write_bytes(data)
            return self._run(["--output", "-", str(p)]).stdout

    def detached(self, data: bytes, sig: bytes) -> None:
        with tempfile.TemporaryDirectory(prefix="echo-sums-") as d:
            (Path(d) / "data").write_bytes(data)
            (Path(d) / "data.gpg").write_bytes(sig)
            self._run([str(Path(d) / "data.gpg"), str(Path(d) / "data")])


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Blobs:
    """Downloads, content-addressed by sha256 and verified BEFORE they are
    named. A blob present under its hash has already been checked."""

    def __init__(self, root: Path, fetch: Fetcher) -> None:
        self.root = Path(root)
        self.fetch = fetch
        self.root.mkdir(parents=True, exist_ok=True)

    def get(self, url: str, sha256: str, size: int | None = None) -> Path:
        sha256 = sha256.lower()
        if not _SHA_RE.match(sha256):
            raise VerificationError(f"bad sha256 for {url}: {sha256!r}")
        dest = self.root / sha256
        if dest.is_file() and sha256_file(dest) == sha256:
            return dest
        tmp = self.root / f".dl-{sha256}-{os.getpid()}"
        try:
            self.fetch(url, tmp, size if size else MAX_FILE_BYTES)
            got = sha256_file(tmp)
            if got != sha256:
                raise VerificationError(f"sha256 mismatch for {url}: expected {sha256}, got {got}")
            if size is not None and tmp.stat().st_size != size:
                raise VerificationError(f"size mismatch for {url}: expected {size}, "
                                        f"got {tmp.stat().st_size}")
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        return dest

    def get_unverified(self, url: str) -> bytes:
        """Small metadata whose authenticity is checked by the CALLER (a
        signature): InRelease, SHA256SUMS(.gpg)."""
        with tempfile.TemporaryDirectory(prefix="echo-meta-") as d:
            p = Path(d) / "f"
            self.fetch(url, p, 64 * 1024 * 1024)
            return p.read_bytes()


def _inrelease_hashes(plain: str) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    in_sha = False
    for line in plain.splitlines():
        if not line.startswith(" "):
            in_sha = line.strip() == "SHA256:"
            continue
        if in_sha:
            parts = line.split()
            if len(parts) == 3 and _SHA_RE.match(parts[0]):
                out[parts[2]] = (parts[0], int(parts[1]))
    return out


def load_index(suite: str, blobs: Blobs, trust: Gpgv, mirror: str = MIRROR) -> Index:
    idx = Index()
    for pocket in POCKETS:
        dist = f"{suite}{pocket}"
        plain = trust.clearsigned(blobs.get_unverified(f"{mirror}/dists/{dist}/InRelease"))
        text = plain.decode("utf-8", "replace")
        fields = next(iter(iter_stanzas(text.split("\nMD5Sum:")[0].splitlines())), {})
        # A validly-signed InRelease for a DIFFERENT suite is a replay, not
        # the thing we asked for.
        if fields.get("Suite") != dist:
            raise VerificationError(f"InRelease for {dist} says Suite: {fields.get('Suite')!r}")
        hashes = _inrelease_hashes(text)
        for comp in COMPONENTS:
            for ext, opener in ((".xz", lzma.open), (".gz", gzip.open)):
                rel = f"{comp}/binary-{ARCH}/Packages{ext}"
                if rel in hashes:
                    sha, size = hashes[rel]
                    path = blobs.get(f"{mirror}/dists/{dist}/{rel}", sha, size)
                    with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                        idx.add_stanzas(iter_stanzas(f), pocket=dist)
                    break
            else:
                raise VerificationError(f"InRelease for {dist} lists no {comp} Packages index")
    return idx


def _base_version_key(name: str) -> tuple:
    m = re.match(r"ubuntu-base-(\d+)\.(\d+)(?:\.(\d+))?-base-", name)
    return tuple(int(x or 0) for x in m.groups()) if m else (0,)


def fetch_base(suite_key: tuple[str, str], blobs: Blobs, trust: Gpgv,
               cdimage: str = CDIMAGE) -> dict:
    rel = SUITES[suite_key]["base_release"]
    d = f"{cdimage}/{rel}/release"
    sums = blobs.get_unverified(f"{d}/SHA256SUMS")
    sig = blobs.get_unverified(f"{d}/SHA256SUMS.gpg")
    trust.detached(sums, sig)
    cands = []
    for line in sums.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and _SHA_RE.match(parts[0]):
            name = parts[1].lstrip("*")
            if re.fullmatch(rf"ubuntu-base-[\d.]+-base-{ARCH}\.tar\.gz", name):
                cands.append((_base_version_key(name), name, parts[0]))
    if not cands:
        raise ImageError(f"no {ARCH} Ubuntu Base tarball listed in {d}/SHA256SUMS")
    _, name, sha = max(cands)
    url = f"{d}/{name}"
    return {"name": name, "sha256": sha, "url": url, "path": blobs.get(url, sha)}


# ------------------------------------------------------------ extract --

def _member_parts(name: str) -> list[str]:
    n = name
    if n.startswith("/"):
        raise UnsafeArchive(f"absolute member path {name!r}")
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise UnsafeArchive(f"member path {name!r} climbs with '..'")
    return parts


def _resolve(root: Path, parts: list[str], *, follow_last: bool) -> Path:
    """Where ``parts`` lands under ``root`` with CHROOT semantics.

    An absolute link target restarts at ``root``, never at the host's /. A
    relative ``..`` that would climb above ``root`` is refused. The result is
    always ``root`` joined with plain names, no component of which (except
    possibly the last, when follow_last=False) is a symlink."""
    stack: list[str] = []
    todo = list(parts)
    hops = 0
    while todo:
        p = todo.pop(0)
        if p in ("", "."):
            continue
        if p == "..":
            if not stack:
                raise UnsafeArchive(f"{'/'.join(parts)!r} resolves above the image root")
            stack.pop()
            continue
        cur = root.joinpath(*stack, p)
        if cur.is_symlink() and (todo or follow_last):
            hops += 1
            if hops > 40:
                raise UnsafeArchive(f"symlink loop resolving {'/'.join(parts)!r}")
            tgt = os.readlink(cur)
            if tgt.startswith("/"):
                stack = []
            todo = tgt.split("/") + todo
            continue
        stack.append(p)
    return root.joinpath(*stack)


def _mkdirs(root: Path, parts: list[str]) -> Path:
    """mkdir -p under chroot semantics; returns the real directory."""
    cur: list[str] = []
    real = root
    for p in parts:
        cur.append(p)
        real = _resolve(root, cur, follow_last=True)
        if not real.exists() and not real.is_symlink():
            # parents=True: a link may point at a deep path the image does not
            # have yet. Safe — _resolve already followed every existing link,
            # so every component it returns is a plain name under root.
            try:
                real.mkdir(mode=0o755, parents=True)
            except OSError as e:
                raise UnsafeArchive(f"cannot create {'/'.join(cur)!r} in the image: {e}") from e
        elif not real.is_dir():
            raise UnsafeArchive(f"{'/'.join(cur)!r} is not a directory in the image")
    return real


def _check_link_target(root: Path, link_dir: Path, target: str) -> None:
    """A RELATIVE symlink may not point above the rootfs. Absolute targets
    are interpreted inside the image by _resolve and by systemd's chroot."""
    if target.startswith("/"):
        return
    depth = len(link_dir.relative_to(root).parts)
    for p in target.split("/"):
        if p == "..":
            depth -= 1
            if depth < 0:
                raise UnsafeArchive(f"symlink -> {target!r} escapes the image root")
        elif p not in ("", "."):
            depth += 1


def safe_extract(tf: tarfile.TarFile, root: Path) -> int:
    """Extract every member of ``tf`` into ``root``; returns files written.

    Never calls tarfile's own extract: every write goes through _resolve so a
    member can only ever land in the rootfs."""
    root = Path(os.path.realpath(root))
    n = 0
    for m in tf:
        parts = _member_parts(m.name)
        if not parts:
            continue
        if m.isdir():
            d = _mkdirs(root, parts)
            os.chmod(d, (m.mode & 0o777) | 0o700)
            continue
        if m.ischr() or m.isblk() or m.isfifo():
            continue                       # PrivateDevices= provides /dev
        parent = _mkdirs(root, parts[:-1])
        dest = parent / parts[-1]
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.exists():
            if dest.is_dir() and m.issym():
                continue                   # dpkg keeps a real dir over a link
            raise UnsafeArchive(f"{m.name!r} would replace a directory")
        if m.issym():
            _check_link_target(root, parent, m.linkname)
            os.symlink(m.linkname, dest)
        elif m.islnk():
            src = _resolve(root, _member_parts(m.linkname), follow_last=False)
            if src.is_symlink() or not src.is_file():
                raise UnsafeArchive(f"hardlink {m.name!r} -> {m.linkname!r} is not a file in the image")
            os.link(src, dest)
        elif m.isreg():
            fh = tf.extractfile(m)
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(fh, out, 1 << 20)
            os.chmod(dest, m.mode & 0o777)  # setuid/setgid/sticky dropped
            n += 1
    return n


def _ar_members(data: bytes) -> dict[str, bytes]:
    if not data.startswith(b"!<arch>\n"):
        raise ImageError("not a .deb (no ar magic)")
    out: dict[str, bytes] = {}
    off = 8
    while off + 60 <= len(data):
        hdr = data[off:off + 60]
        name = hdr[:16].decode("ascii", "replace").strip().rstrip("/")
        size = int(hdr[48:58].decode("ascii").strip())
        off += 60
        out[name] = data[off:off + size]
        off += size + (size & 1)
    return out


def _decompress(name: str, blob: bytes) -> bytes:
    if name.endswith(".xz"):
        return lzma.decompress(blob)
    if name.endswith(".gz"):
        return gzip.decompress(blob)
    if name.endswith(".bz2"):
        return bz2.decompress(blob)
    if name.endswith(".zst"):
        r = subprocess.run(["zstd", "-dc", "-q"], input=blob, capture_output=True, timeout=300)
        if r.returncode != 0:
            raise ImageError(f"zstd failed: {r.stderr.decode()[:200]}")
        return r.stdout
    if name.endswith(".tar"):
        return blob
    raise ImageError(f"unknown deb member compression: {name}")


def extract_deb(path: Path, root: Path) -> int:
    members = _ar_members(Path(path).read_bytes())
    data_name = next((k for k in members if k.startswith("data.tar")), None)
    if not data_name:
        raise ImageError(f"{path} has no data.tar member")
    raw = _decompress(data_name, members[data_name])
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        return safe_extract(tf, root)


def _ca_bundle(root: Path) -> int:
    """update-ca-certificates, the ONE postinst whose absence breaks a TLS
    client outright: without /etc/ssl/certs/ca-certificates.crt GnuTLS and
    OpenSSL trust nothing. ca-certificates' conf file is itself generated by
    its postinst (debconf), so the packaged default is reproduced instead:
    every certificate under /usr/share/ca-certificates, sorted. Returns the
    number of certificates, 0 when the package is not in the image."""
    share = _resolve(root, ["usr", "share", "ca-certificates"], follow_last=True)
    if not share.is_dir():
        return 0
    pems = []
    for dp, _dns, fns in sorted(os.walk(share)):
        for fn in sorted(fns):
            f = Path(dp) / fn
            if fn.endswith(".crt") and f.is_file() and not f.is_symlink():
                body = f.read_bytes()
                if b"-----BEGIN CERTIFICATE-----" in body:
                    pems.append(body if body.endswith(b"\n") else body + b"\n")
    if not pems:
        return 0
    certs = _mkdirs(root, ["etc", "ssl", "certs"])
    dest = certs / "ca-certificates.crt"
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    dest.write_bytes(b"".join(pems))
    os.chmod(dest, 0o644)
    return len(pems)


def _finalize(root: Path) -> dict:
    """Mountpoints the unit needs, a working /bin/sh, and the CA bundle."""
    for d in MOUNT_DIRS:
        _mkdirs(root, d.split("/"))
    for f in MOUNT_FILES:
        parts = f.split("/")
        parent = _mkdirs(root, parts[:-1])
        dest = parent / parts[-1]
        # A symlink here (Ubuntu's resolv.conf -> ../run/systemd/...) would
        # send systemd's bind somewhere that does not exist in the image.
        if dest.is_symlink():
            dest.unlink()
        if not dest.exists():
            dest.write_bytes(b"")
            os.chmod(dest, 0o644)
    tmp = _resolve(root, ["tmp"], follow_last=True)
    os.chmod(tmp, 0o1777)
    sh = _resolve(root, ["bin", "sh"], follow_last=True)
    if not sh.is_file() or not os.access(sh, os.X_OK):
        raise ImageError("the image has no executable /bin/sh")
    return {"ca_bundle_certs": _ca_bundle(root)}


def _du(root: Path) -> int:
    total = 0
    for dp, dns, fns in os.walk(root):
        for fn in fns:
            try:
                st = os.lstat(os.path.join(dp, fn))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_blocks * 512
    return total


# ------------------------------------------------------------- the cache --

def image_id(norm: dict, base_sha: str, pkgs: list[Pkg]) -> str:
    doc = {"runtime_image": norm, "base_sha256": base_sha,
           "packages": sorted([p.name, p.version, p.sha256] for p in pkgs),
           "mounts": MOUNT_LAYOUT}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _manifests(images_dir: Path) -> list[dict]:
    out = []
    for d in images_dir.glob("*"):
        mf = d / "manifest.json"
        if d.is_dir() and not d.name.startswith(".") and mf.is_file():
            try:
                out.append(json.loads(mf.read_text()))
            except (OSError, ValueError):
                continue
    return sorted(out, key=lambda m: m.get("built_at", 0), reverse=True)


def prune(images_dir: Path, keep_id: str, kept: int = IMAGES_KEPT) -> list[str]:
    removed = []
    keep = {keep_id}
    for m in _manifests(images_dir):
        if len(keep) >= kept:
            break
        keep.add(m["id"])
    for d in images_dir.glob("*"):
        if d.is_dir() and d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    return removed


def _result(images_dir: Path, mf: dict, reused: bool) -> dict:
    return {"id": mf["id"], "rootfs": str(images_dir / mf["id"] / "rootfs"),
            "manifest": mf, "reused": reused}


def ensure_image(images_dir: Path, runtime_image: dict, *, cache_dir: Path,
                 refresh: bool = False, fetch: Fetcher | None = None,
                 trust: Gpgv | None = None, mirror: str = MIRROR,
                 cdimage: str = CDIMAGE, now: float | None = None,
                 overlay=None) -> dict:
    """Build (or reuse) the image for ``runtime_image`` under ``images_dir``.

    Returns {"id", "rootfs", "manifest", "reused"}. Serialised per images_dir
    by a flock, so two installs of the same app cannot interleave a build.

    ``overlay`` lays app-owned bytes over the
    finished rootfs — app_private_net.AppOverlay: the record's sha256-pinned
    artifacts and its sandbox mountpoints. It exposes ``key`` (a JSON-able
    dict naming exactly what it adds; part of the image id, so different
    artifact bytes are a different image) and ``apply(rootfs) -> dict``
    (runs as echo, never executes anything it lays down). No overlay = the
    id, manifest and tree are exactly what they were before overlays."""
    norm = normalize(runtime_image)
    images_dir = Path(images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    okey = dict(overlay.key) if overlay is not None else None
    with open(images_dir / ".lock", "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        if not refresh:
            for mf in _manifests(images_dir):
                if mf.get("spec") == norm and mf.get("overlay") == okey \
                        and mf.get("mounts") == MOUNT_LAYOUT \
                        and now - mf.get("built_at", 0) < MAX_AGE_S \
                        and (images_dir / mf["id"] / "rootfs").is_dir():
                    return _result(images_dir, mf, True)
        started = time.monotonic()
        blobs = Blobs(cache_dir, fetch or http_fetch)
        trust = trust or Gpgv()
        base = fetch_base((norm["distro"], norm["suite"]), blobs, trust, cdimage=cdimage)
        with tarfile.open(base["path"], "r:gz") as tf:
            try:
                status = tf.extractfile("./var/lib/dpkg/status").read().decode("utf-8", "replace")
            except KeyError:
                status = tf.extractfile("var/lib/dpkg/status").read().decode("utf-8", "replace")
        installed = installed_from_status(status)
        index = load_index(norm["suite"], blobs, trust, mirror=mirror)
        pkgs = resolve(norm["packages"], index, installed)
        iid = image_id(norm, base["sha256"], pkgs)
        if okey is not None:
            iid = hashlib.sha256(json.dumps({"image": iid, "overlay": okey}, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
        final = images_dir / iid
        if (final / "manifest.json").is_file() and (final / "rootfs").is_dir():
            mf = json.loads((final / "manifest.json").read_text())
            mf["built_at"] = now                       # still current: re-arm the age
            # Replaced, not written in place: an earlier build may have run as root.
            new = final / f".manifest-{os.getpid()}"
            new.unlink(missing_ok=True)
            new.write_text(json.dumps(mf, indent=2, sort_keys=True))
            os.replace(new, final / "manifest.json")
            prune(images_dir, iid)
            return _result(images_dir, mf, True)
        total = sum(p.size for p in pkgs)
        if total > MAX_TOTAL_BYTES:
            raise ImageError(f"resolved {len(pkgs)} packages = {total} bytes, over the "
                             f"{MAX_TOTAL_BYTES}-byte cap")
        for stale in images_dir.glob(".build-*"):
            shutil.rmtree(stale, ignore_errors=True)
        build = images_dir / f".build-{iid[:16]}-{os.getpid()}"
        rootfs = build / "rootfs"
        try:
            rootfs.mkdir(parents=True)
            os.chmod(build, 0o755)
            os.chmod(rootfs, 0o755)
            with tarfile.open(base["path"], "r:gz") as tf:
                safe_extract(tf, rootfs)
            files = 0
            for p in pkgs:
                deb = blobs.get(f"{mirror}/{p.filename}", p.sha256, p.size or None)
                files += extract_deb(deb, rootfs)
            fin = _finalize(rootfs)
            if overlay is not None:
                fin["overlay_result"] = overlay.apply(rootfs)
                fin["overlay"] = okey
            mf = {**fin,"id": iid, "spec": norm, "arch": ARCH, "mounts": MOUNT_LAYOUT,
                  "base": {k: base[k] for k in ("name", "sha256", "url")},
                  "packages": [{"name": p.name, "version": p.version, "sha256": p.sha256,
                                "size": p.size, "pocket": p.pocket, "filename": p.filename}
                               for p in pkgs],
                  "package_count": len(pkgs), "package_files": files,
                  "mirror": mirror, "keyring": trust.keyring if hasattr(trust, "keyring") else None,
                  "built_at": now, "build_seconds": round(time.monotonic() - started, 1),
                  "rootfs_bytes": _du(rootfs)}
            (build / "manifest.json").write_text(json.dumps(mf, indent=2, sort_keys=True))
            os.replace(build, final)
        finally:
            if build.exists():
                shutil.rmtree(build, ignore_errors=True)
        prune(images_dir, iid)
        log.info("app_image: built %s (%d packages, %.1fs)", iid[:12], len(pkgs),
                 mf["build_seconds"])
        return _result(images_dir, mf, False)


if __name__ == "__main__":                     # pragma: no cover — an operator
    import argparse
    ap = argparse.ArgumentParser(description="build a service app's runtime image")
    ap.add_argument("slug")
    ap.add_argument("packages", nargs="+")
    ap.add_argument("--suite", default="noble")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    from neo.core.paths import apps_root
    root = Path(env_get("NEO_APP_SERVICE_ROOT", str(apps_root())))
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", a.slug):
        raise SystemExit(f"bad slug {a.slug!r}")
    res = ensure_image(root / a.slug / "images",
                       {"distro": "ubuntu", "suite": a.suite, "packages": a.packages},
                       cache_dir=root / ".image-cache", refresh=a.refresh)
    mf = res["manifest"]
    print(json.dumps({"id": res["id"], "rootfs": res["rootfs"], "reused": res["reused"],
                      "package_count": mf["package_count"], "build_seconds": mf["build_seconds"],
                      "rootfs_bytes": mf["rootfs_bytes"], "base": mf["base"]["name"]}, indent=2))
