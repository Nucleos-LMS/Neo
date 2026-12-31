"""The home VM: a plain browser in a small Linux VM on the requester's own Mac,
driven only by screenshots and OS-level mouse/keyboard input.

WHY. Google refuses sign-in from an automated
browser. That covers every Chrome reached over CDP (``--remote-debugging``
is visible to the page) and browsers on a server. A personal Google account
(Photos, Drive, Gmail on a consumer login) therefore cannot be used by an app
run from this server or over the desktop bridge. So the run drives a browser
with no debugging connection: Debian Chromium on an Xvfb display inside a Lima VM
on the requester's Mac. Input is xdotool, the eyes are an X screenshot, and
traffic leaves from the home connection. The browser itself is unmodified; a
site sees ordinary mouse and keyboard events, although Neo is sending them.

TRANSPORT. Nothing new opens on the Mac. The fast path
is the agent INSIDE the VM (``home_vm_assets/vm_agent.py``),
which holds one outbound WebSocket to this server; ``home_vm_link`` carries
each step over it as a single round trip, with no database write per action.
``install_agent()`` puts it there. When no agent is connected (not installed
yet, the Mac asleep, a reconnect in progress) a step falls back to one
command on Neo Desktop's remote terminal (``device_control``), which
long-polls OUT to this server and runs as the user. The terminal is owner-only
and off until the owner turns it on per device. The VM's VNC answers on the
Mac's 127.0.0.1 only, for ``view`` (a human signing in).

ENTITLEMENT. An app reaches this through the ``home_vm`` permission
(``org_apps.PERMISSIONS``), declared on the record and granted by a human,
pinned to one device (the record's ``device``, because the VM lives on exactly
one Mac). The sandbox never sees a device id or a terminal. ``VmRelay``
gives it a loopback door with a fixed verb list, the same idea as
``app_egress_proxy.BridgeRelay`` for CDP.

HOST ASSETS live next to this file (``home_vm_assets/``): ``homevm.sh`` (the
verbs, installed at ``~/.neo/homevm/homevm.sh``) and ``neo-vm.yaml`` (the
Lima template). ``install()`` ships both over the terminal.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import shlex
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

ASSETS = Path(__file__).with_name("home_vm_assets")
HOST_SCRIPT = "~/.neo/homevm/homevm.sh"
SCREEN = (1440, 900)                 # the Xvfb geometry in neo-vm.yaml
PILOT_PURPOSE = "home_vm_pilot"     # deep tier; re-routable in Settings > Models
TOOLSET = "computer_toolset_20260801"
PILOT_MAX_STEPS = 60
_KEY_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,40}$")
# The clipboard: at most this much text either way, staged in chunks that
# fit one terminal command's secret argument (device_control.MAX_CMD_LEN).
CLIP_MAX_BYTES = 100_000
CLIP_CHUNK = 6000
# What the Mac's homevm.sh should be; refresh_script() replaces a stale one.
HOST_SCRIPT_SHA = hashlib.sha256((ASSETS / "homevm.sh").read_bytes()).hexdigest()
_URL_RE = re.compile(r"^https?://[^\s'\"`$\\]{1,2000}$")
# Verbs the in-VM agent runs (home_vm_link.OPS). A step that reached the agent
# and timed out is retried on the terminal only when repeating it is harmless.
FAST_OPS = frozenset({"shot", "click", "drag", "move", "mdown", "mup", "where",
                      "type", "key", "scroll", "open", "health"})
IDEMPOTENT_OPS = frozenset({"shot", "where", "move", "health"})

# VM SIZE. A 2 CPU / 3 GiB guest is too small: with
# many Chromium windows open it hangs (slow clicks, screenshots timing out)
# and crashes tabs ("Aw, Snap!"). homevm.sh sizes the VM from its Mac
# (create, and every start of a stopped VM); this is the same math, for the
# tests and for reports. Unreadable host specs fall back to 4 CPUs / 6 GiB.
VM_MEM_MIN_GIB, VM_MEM_MAX_GIB, VM_MEM_FALLBACK_GIB = 4, 8, 6
VM_CPU_MIN, VM_CPU_MAX, VM_CPU_FALLBACK = 2, 4, 4
MEM_WARN_PCT = 85.0          # guest memory above this is reported as a warning


def vm_size(host_mem_bytes: Any, host_cpus: Any) -> tuple[int, int]:
    """``(cpus, memory_gib)`` for a VM on a host with this much RAM and these
    many cores: half of each, memory clamped to 4..8 GiB and CPUs to 2..4."""
    try:
        mb = int(host_mem_bytes)
    except (TypeError, ValueError):
        mb = 0
    try:
        nc = int(host_cpus)
    except (TypeError, ValueError):
        nc = 0
    mem = (_clamp(mb // 2 // (1 << 30), VM_MEM_MIN_GIB, VM_MEM_MAX_GIB)
           if mb > 0 else VM_MEM_FALLBACK_GIB)
    cpus = _clamp(nc // 2, VM_CPU_MIN, VM_CPU_MAX) if nc > 0 else VM_CPU_FALLBACK
    return cpus, mem


_KV_RE = re.compile(r"([a-z_]+)=([0-9]+(?:\.[0-9]+)?)")


def parse_health(msg: str) -> dict:
    """The ``health`` verb's ``total_kb=.. avail_kb=.. swap_used_kb=..
    windows=.. cpus=.. load=..`` line -> the report ``neo vm`` shows, with a
    ``warning`` when guest memory is over MEM_WARN_PCT."""
    kv = {k: float(v) for k, v in _KV_RE.findall(msg or "")}
    total = kv.get("total_kb") or 0.0
    if total <= 0:
        raise HomeVMError(f"health: unreadable answer {str(msg)[:120]!r}")
    avail = min(kv.get("avail_kb", 0.0), total)
    used = total - avail
    pct = round(100.0 * used / total, 1)
    out: dict[str, Any] = {
        "mem_total_mb": int(total // 1024), "mem_used_mb": int(used // 1024),
        "mem_available_mb": int(avail // 1024), "mem_pct": pct,
        "swap_used_mb": int(kv.get("swap_used_kb", 0.0) // 1024),
        "windows": int(kv["windows"]) if "windows" in kv else None,
        "cpus": int(kv["cpus"]) if "cpus" in kv else None,
        "load": kv.get("load"), "warning": None}
    if pct > MEM_WARN_PCT:
        out["warning"] = (f"guest memory {pct:.0f}% used ({out['mem_used_mb']} of "
                          f"{out['mem_total_mb']} MB, {out['windows']} windows): close "
                          "idle tabs (neo vm reap) or resize the VM (neo vm resize)")
    return out
# The computer toolset maps screenshot pixels 1:1 up to this long edge and
# does not downscale; a bigger display is scaled for the model and its
# coordinates are mapped back (see ModelView).
MODEL_MAX_EDGE = 2576



def pilot_model() -> str:
    """The VM pilot's model: the engine's deep tier, routable as ``home_vm_pilot``."""
    from neo.core.intelligence import model_for
    return model_for(PILOT_PURPOSE, "deep")


class HomeVMError(RuntimeError):
    """A step failed; the message names the step and the device's words."""


class VmBusy(HomeVMError):
    """A background run could not get its turn on the VM back in time."""


# --------------------------------------------------------------------------
# one device, one VM
# --------------------------------------------------------------------------

class HomeVM:
    """Steps on the VM of ONE device, as its owner.

    ``runner(command, timeout) -> (exit_code, output)`` is injectable for
    tests. The default enqueues on Neo Desktop's terminal and polls."""

    def __init__(self, device_id: str, requester: str, *,
                 task_number: int | None = None,
                 runner: Callable[[str, int], tuple[int | None, str]] | None = None,
                 label: str | None = None,
                 link: Callable[..., tuple[dict, bytes]] | None = None):
        self.device_id, self.requester = device_id, requester
        self.task_number, self.label = task_number, label or device_id
        self._real = runner is None
        self._run = runner or self._terminal
        self._lock = threading.Lock()   # one step at a time on one display
        self._script_ok = False         # the Mac's homevm.sh matches ours
        # ``link(device_id, op, args, timeout) -> (header, payload)``: the
        # agent's realtime channel. Real VMs use home_vm_link.call; a test
        # with an injected runner has none unless it passes one.
        if link is None and self._real:
            from neo.domain import home_vm_link
            link = home_vm_link.call
        self._link = link
        self.last_via = ""              # "agent" | "terminal": the last step's path

    # -- transport ---------------------------------------------------------
    def _terminal(self, command: str, timeout: int, *, secret: str | None = None,
                  discard: bool = False) -> tuple[int | None, str]:
        """One command on the device's terminal; ``(exit_code, output)``.

        ``secret`` fills ``device_control.SECRET_SLOT`` at delivery and is
        never written to the database (typed text: passwords go through the
        pane). The command then opens with a comment line long enough that
        Neo Desktop's local log (the first 120 characters of each command)
        never reaches the argument either. ``discard`` drops the row once
        read (the pane's screen frames)."""
        from neo.core import device_control as dc
        if secret is not None:
            command = _WITHHELD + command
        try:
            cmd = dc.enqueue(self.device_id, command, requested_by=self.requester,
                             is_owner=True, timeout_secs=timeout,
                             task_number=self.task_number, secret=secret)
        except dc.PermissionRefused as e:
            raise HomeVMError(f"{self.label}: {e}") from None
        deadline = time.monotonic() + timeout + 90   # + the long-poll delivery
        while time.monotonic() < deadline:
            seen = dc.generation(self.device_id)
            got = dc.get(cmd["id"]) or {}
            if got.get("status") not in ("queued", "running"):
                if discard:
                    dc.discard(cmd["id"])
                if got.get("error") and got.get("exit_code") is None:
                    raise HomeVMError(f"{self.label}: {got['error']}")
                return got.get("exit_code"), got.get("output") or ""
            # The report lands in the web process: wake on it there. Anywhere
            # else (the session worker's app runs) this is a 0.25s re-read.
            dc.wait_change(self.device_id, seen, 0.25)
        dc._SECRETS.pop(cmd["id"], None)  # noqa: SLF001 - never delivered
        raise HomeVMError(f"{self.label}: no answer in {timeout + 90}s "
                          "(the Mac may be asleep or Neo Desktop closed)")

    def _call(self, command: str, timeout: int, *, secret: str | None = None,
              discard: bool = False) -> tuple[int | None, str]:
        """Run under the display lock. An injected test runner sees the
        command with the secret already in place (it IS the device)."""
        from neo.core.device_control import SECRET_SLOT
        with self._lock:
            if self._real:
                return self._terminal(command, timeout, secret=secret, discard=discard)
            if secret is not None:
                command = command.replace(SECRET_SLOT, shlex.quote(secret), 1)
            return self._run(command, timeout)

    def _fast(self, args: tuple, *, secret: str | None = None,
              timeout: int = 60) -> tuple[dict, bytes] | None:
        """One verb over the agent link, or None when it cannot be used (no
        agent connected: nothing reached the VM, so the terminal path is
        safe). The caller holds the display lock."""
        op = str(args[0])
        if self._link is None or op not in FAST_OPS:
            return None
        from neo.domain.home_vm_link import LinkTimeout, LinkUnavailable
        rest = [str(a) for a in args[1:]] + ([secret] if secret is not None else [])
        try:
            got = self._link(self.device_id, op, rest, float(timeout))
        except LinkUnavailable:
            return None
        except LinkTimeout as e:
            if op in IDEMPOTENT_OPS:
                log.info("home_vm %s on %s: agent timed out, using the terminal",
                         op, self.label)
                return None
            raise HomeVMError(f"{op} on {self.label}: the VM agent took the step "
                              f"but did not answer ({e})") from None
        self.last_via = "agent"
        return got

    def _step(self, *args: Any, timeout: int = 60, secret: str | None = None,
              fast: bool = True) -> dict:
        from neo.core.device_control import SECRET_SLOT
        if fast and str(args[0]) in FAST_OPS and self._link is not None:
            with self._lock:
                got = self._fast(args, secret=secret, timeout=timeout)
            if got is not None:
                hdr = got[0]
                if not hdr.get("ok"):
                    raise HomeVMError(f"{args[0]} on {self.label}: "
                                      f"{hdr.get('msg') or hdr.get('err') or 'failed'}")
                return {"ok": True, "step": hdr.get("step") or str(args[0]),
                        "msg": hdr.get("msg") or ""}
        self.last_via = "terminal"
        command = " ".join([HOST_SCRIPT] + [shlex.quote(str(a)) for a in args]
                           + ([SECRET_SLOT] if secret is not None else []))
        code, out = self._call(command, timeout, secret=secret)
        last = _last_json(out)
        if _unknown_verb(last) and not self._script_ok:
            # The Mac's homevm.sh predates this verb (a stale
            # script answered "unknown: newwin" and `neo vm ensure` could not
            # heal it). Replace the script (sha-checked, only the script; the
            # agent token is untouched) and retry ONCE. refresh_script sets
            # _script_ok, so a verb the current script also lacks fails below
            # instead of looping.
            log.info("home_vm: %s answered %r; refreshing homevm.sh",
                     self.label, (last or {}).get("msg"))
            self.refresh_script()
            code, out = self._call(command, timeout, secret=secret)
            last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            msg = (last or {}).get("msg") or out.strip()[-300:] or f"exit {code}"
            raise HomeVMError(f"{args[0]} on {self.label}: {msg}")
        return last

    # -- verbs ---------------------------------------------------------------
    def status(self) -> dict:
        return self._step("status")

    def ensure(self) -> dict:
        # ``ensure`` is what sizes a stopped VM: bring the Mac's
        # script up to date first, or an old one starts it at its old size.
        # (An injected test runner IS the device: nothing to refresh there.)
        if self._real:
            try:
                self.refresh_script()
            except HomeVMError:
                log.warning("home_vm: script refresh before ensure failed on %s",
                            self.label, exc_info=True)
        return self._step("ensure", timeout=300)

    def health(self, timeout: int = 20) -> dict:
        """The guest's memory and browser windows (``parse_health``): the
        agent's ``health`` op when it is connected, else the terminal. An
        agent from before this op existed says "unknown op": the terminal answers
        (and a stale homevm.sh is refreshed by ``_step`` on its way)."""
        try:
            r = self._step("health", timeout=timeout)
        except HomeVMError as e:
            if "unknown op" not in str(e):
                raise
            r = self._step("health", timeout=timeout, fast=False)
        return parse_health(str(r.get("msg") or ""))

    def size(self) -> dict:
        """What this Mac's VM should get and what its config says now:
        ``{cpus, mem_gib, have_cpus, have_mem_gib}`` (have_* None if unknown)."""
        r = self._step("size", timeout=60)
        kv = dict(re.findall(r"([a-z_]+)=(\S+)", str(r.get("msg") or "")))

        def num(k):
            try:
                return int(float(kv[k]))
            except (KeyError, ValueError):
                return None
        return {"cpus": num("cpus"), "mem_gib": num("mem_gib"),
                "have_cpus": num("have_cpus"), "have_mem_gib": num("have_mem_gib")}

    def resize(self) -> dict:
        """Apply the host-derived size NOW: stop, resize, start (~1 min).
        Every window closes; the disk and Chromium profiles are kept."""
        r = self._step("resize", timeout=420)
        try:
            from neo.domain import vm_windows
            vm_windows.forget_focus(self.device_id)
        except Exception:  # noqa: BLE001
            pass
        return r

    def screenshot(self, *, frame: bool = False) -> bytes:
        """The WHOLE X display (the root window) at native size, as JPEG:
        never a crop or a single window. ``frame``: one of the pane's live
        frames, so a terminal row is dropped once read (device_control.discard)."""
        if self._link is not None:
            with self._lock:
                got = self._fast(("shot",), timeout=20)
            if got is not None:
                hdr, jpeg = got
                if not hdr.get("ok") or not jpeg.startswith(b"\xff\xd8"):
                    raise HomeVMError(f"screenshot on {self.label}: "
                                      f"{hdr.get('msg') or 'not a JPEG'}")
                return jpeg
        self.last_via = "terminal"
        code, out = self._call(f"{HOST_SCRIPT} shot", 60, discard=frame)
        m = re.search(r"JPEG:([A-Za-z0-9+/=]+)", out)
        if code != 0 or not m:
            raise HomeVMError(f"screenshot on {self.label}: "
                              f"{(_last_json(out) or {}).get('msg') or out.strip()[-300:]}")
        return base64.b64decode(m.group(1))

    def click(self, x: int, y: int, count: int = 1, button: int = 1,
              mods: str = "") -> dict:
        x, y = _xy(x, y)
        count = _clamp(count, 1, 3)
        if button not in (1, 2, 3):
            raise ValueError("button must be 1, 2 or 3")
        args: list[Any] = ["click", x, y, count, button]
        if mods:
            args.append("+".join(_key(k) for k in str(mods).split("+") if k))
        return self._step(*args)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> dict:
        return self._step("drag", *_xy(x1, y1), *_xy(x2, y2))

    def move(self, x: int, y: int) -> dict:
        return self._step("move", *_xy(x, y))

    def mouse_down(self) -> dict:
        return self._step("mdown")

    def mouse_up(self) -> dict:
        return self._step("mup")

    def _steps(self, *steps: tuple) -> dict:
        """Several host verbs as one unit: back to back over the agent link
        under one hold of the display lock, else in ONE terminal round trip
        chained with &&. The first failure stops the chain."""
        if self._link is not None and all(str(st[0]) in FAST_OPS for st in steps):
            with self._lock:
                last: dict | None = None
                for i, st in enumerate(steps):
                    got = self._fast(st)
                    if got is None:
                        if i == 0:
                            break           # nothing ran: the terminal does it all
                        raise HomeVMError(f"{st[0]} on {self.label}: the VM agent "
                                          "dropped mid-sequence")
                    if not got[0].get("ok"):
                        raise HomeVMError(f"{st[0]} on {self.label}: "
                                          f"{got[0].get('msg') or 'failed'}")
                    last = {"ok": True, "step": got[0].get("step") or str(st[0]),
                            "msg": got[0].get("msg") or ""}
                if last is not None:
                    return last
        self.last_via = "terminal"
        command = " && ".join(" ".join([HOST_SCRIPT] + [shlex.quote(str(a)) for a in st])
                              for st in steps)
        code, out = self._call(command, 60)
        last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            msg = (last or {}).get("msg") or out.strip()[-300:] or f"exit {code}"
            raise HomeVMError(f"{steps[-1][0]} on {self.label}: {msg}")
        return last

    def press(self, x: int, y: int) -> dict:
        """Move to (x, y) and hold the left button (a long press). The host's
        mdown presses at the CURRENT cursor, so the move comes first."""
        return self._steps(("move", *_xy(x, y)), ("mdown",))

    def release(self, x: int, y: int) -> dict:
        """Move to (x, y) and let the left button go (ends a long press)."""
        return self._steps(("move", *_xy(x, y)), ("mup",))

    def cursor(self) -> tuple[int, int]:
        msg = self._step("where").get("msg", "")
        mx, my = re.search(r"X=(\d+)", msg), re.search(r"Y=(\d+)", msg)
        return (int(mx.group(1)) if mx else 0, int(my.group(1)) if my else 0)

    def type(self, text: str) -> dict:
        if not isinstance(text, str) or len(text) > 4000:
            raise ValueError("type() takes up to 4000 characters")
        # base64 so no character of the text is ever shell syntax; the device
        # reports only the LENGTH back, so a typed secret never lands in output.
        # It travels as the command's SECRET argument: filled in at delivery,
        # never stored in device_commands (the pane types passwords).
        return self._step("type", secret=base64.b64encode(text.encode()).decode())

    def key(self, *keys: str) -> dict:
        if not keys:
            raise ValueError("key() needs at least one key")
        return self._step("key", *(_key(k) for k in keys))

    def scroll(self, direction: str, amount: int = 3) -> dict:
        if direction not in ("up", "down"):
            raise ValueError("scroll direction is up or down")
        return self._step("scroll", direction, _clamp(amount, 1, 30))

    def open(self, url: str) -> dict:
        if not _URL_RE.match(url or ""):
            raise ValueError("open() takes an http(s) URL")
        return self._step("open", url)

    # -- the clipboard ("copy and paste bi directionally") ----------
    def clip_set(self, text: str) -> dict:
        """Make ``text`` the VM's CLIPBOARD. It travels like typed text: as
        the command's SECRET argument (never in device_commands, never in Neo
        Desktop's log), in base64 chunks because one secret is capped at
        ``device_control.MAX_CMD_LEN``. Only sizes ever come back."""
        if not isinstance(text, str) or not text:
            raise ValueError("clip_set needs text")
        raw = text.encode()
        if len(raw) > CLIP_MAX_BYTES:
            raise ValueError(f"clipboard text is capped at {CLIP_MAX_BYTES // 1000} KB")
        self.refresh_script()
        b64 = base64.b64encode(raw).decode()
        for i in range(0, len(b64), CLIP_CHUNK):
            args: list[Any] = ["clipput"] + (["new"] if i == 0 else [])
            self._step_secret(args, b64[i:i + CLIP_CHUNK])
        return self._step("clipset", timeout=180)

    def clip_get(self) -> str:
        """The VM's CLIPBOARD text ('' when it holds none). The command row
        is dropped once read, like a screen frame: what was copied never
        stays in state.db."""
        self.refresh_script()
        code, out = self._call(f"{HOST_SCRIPT} clipget", 180, discard=True)
        m = re.search(r"CLIP:([A-Za-z0-9+/=]*)", out)
        last = _last_json(out)
        if code != 0 or not m or not last or not last.get("ok"):
            raise HomeVMError(f"clipget on {self.label}: "
                              f"{(last or {}).get('msg') or 'no answer from the VM'}")
        raw = base64.b64decode(m.group(1))[:CLIP_MAX_BYTES]
        return raw.decode("utf-8", "replace")

    def _step_secret(self, args: list, secret: str) -> dict:
        """A host verb whose secret argument sits BEFORE the trailing flags."""
        from neo.core.device_control import SECRET_SLOT
        command = " ".join([HOST_SCRIPT, shlex.quote(str(args[0])), SECRET_SLOT]
                           + [shlex.quote(str(a)) for a in args[1:]])
        code, out = self._call(command, 60, secret=secret)
        last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            raise HomeVMError(f"{args[0]} on {self.label}: "
                              f"{(last or {}).get('msg') or f'exit {code}'}")
        return last

    # -- setup ---------------------------------------------------------------
    def refresh_script(self, *, locked: bool = True) -> None:
        """Bring the Mac's homevm.sh up to the one this server ships, once
        per process per device. A new verb (clipput/clipset/clipget) reaches
        a Mac that installed an older script this way, with no install run
        and nothing done by hand: compare the sha, and if it differs replace
        the script (only the script; the VM and its LaunchAgent are left
        alone, and ``ensure`` / the verbs install xclip in the VM)."""
        if self._script_ok:
            return
        call = self._call if locked else self._raw
        code, out = call(f"shasum -a 256 {HOST_SCRIPT} 2>/dev/null || true", 60)
        if HOST_SCRIPT_SHA not in (out or ""):
            code, out = _ship_assets(call, ("homevm.sh",),
                                     "chmod 700 homevm.sh && shasum -a 256 homevm.sh", 120)
            if code != 0 or HOST_SCRIPT_SHA not in (out or ""):
                raise HomeVMError(f"updating the VM script on {self.label}: "
                                  f"{(out or '').strip()[-200:] or f'exit {code}'}")
            log.info("home_vm: refreshed homevm.sh on %s", self.label)
        self._script_ok = True

    def install_agent(self, url: str | None = None) -> dict:
        """Put the realtime agent into the VM (idempotent; re-run to update it
        or to rotate its token). Two terminal commands: refresh the host
        script (it carries the ``agent`` verb), then ship the agent and its
        freshly minted token. The token rides the SECRET slot, so it is never
        stored in device_commands and never written on the Mac's disk."""
        import gzip
        from neo.core.device_control import MAX_CMD_LEN, SECRET_SLOT
        from neo.domain import home_vm_link
        url = url or home_vm_link.agent_url()
        if not re.match(r"^wss?://[A-Za-z0-9.:\-]+/[A-Za-z0-9/_\-]*$", url):
            raise ValueError(f"bad agent URL {url[:120]!r}")
        code, out = _ship_assets(
            self._call, ("homevm.sh", "neo-vm.yaml"),
            "chmod 700 homevm.sh && echo '{\"ok\":true,\"step\":\"assets\",\"msg\":\"ok\"}'",
            120)
        if code != 0 or not (_last_json(out) or {}).get("ok"):
            raise HomeVMError(f"install_agent on {self.label}: {out.strip()[-300:]}")
        agent = base64.b64encode(gzip.compress(
            (ASSETS / "vm_agent.py").read_bytes(), mtime=0)).decode()
        cmd = (f"cd ~/.neo/homevm && printf %s {shlex.quote(agent)} | base64 -D | "
               f"gunzip > vm_agent.py && ./homevm.sh agent {shlex.quote(url)} {SECRET_SLOT}")
        if len(_WITHHELD + cmd) > MAX_CMD_LEN:
            raise HomeVMError(f"install_agent: the agent no longer fits one command "
                              f"({len(cmd)} > {MAX_CMD_LEN})")
        token = home_vm_link.mint(self.device_id, self.requester)
        code, out = self._call(cmd, 180, secret=token)
        last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            raise HomeVMError(f"install_agent on {self.label}: "
                              f"{(last or {}).get('msg') or out.strip()[-300:]}")
        return last

    # -- hang recovery -------------------------------------------
    def _raw(self, command: str, timeout: int) -> tuple[int | None, str]:
        """One terminal command WITHOUT the display lock: a wedged step may
        hold that lock (and the agent link) for its whole transport timeout,
        and the recovery is what unsticks it."""
        if self._real:
            return self._terminal(command, timeout)
        return self._run(command, timeout)

    RECOVER_VERBS = {"input": ("unwedge", 120), "display": ("redisplay", 180),
                     "vm": (None, 420)}

    def recover(self, tier: str) -> str:
        """Unstick the input path, least disruptive first (vm_watchdog picks
        the tier): ``input`` (unwedge: stuck xdotool, held keys/buttons, the
        agent), ``display`` (X, WM, VNC, browser, agent), ``vm`` (stop +
        ensure). Always over the TERMINAL, never the agent link, and never
        under the display lock. The locks a wedged step still holds are
        swapped for fresh ones, so the next step does not queue behind a
        thread that was abandoned."""
        if tier not in self.RECOVER_VERBS:
            raise ValueError(f"unknown recovery tier {tier!r}")
        verb, timeout = self.RECOVER_VERBS[tier]
        command = (f"{HOST_SCRIPT} {verb}" if verb else
                   f"{HOST_SCRIPT} stop; {HOST_SCRIPT} ensure")
        code, out = self._raw(command, timeout)
        last = _last_json(out)
        if _unknown_verb(last):
            self._script_ok = False
            self.refresh_script(locked=False)
            code, out = self._raw(command, timeout)
            last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            raise HomeVMError(f"{tier} recovery on {self.label}: "
                              f"{(last or {}).get('msg') or out.strip()[-300:] or f'exit {code}'}")
        self._lock = threading.Lock()
        return str(last.get("msg") or tier)

    def agent_bench(self) -> dict:
        """Time shots and cursor reads INSIDE the VM (no input is sent)."""
        return self._step("agentbench", timeout=120)

    def install(self) -> dict:
        """Ship homevm.sh + neo-vm.yaml and run ``install`` (idempotent:
        downloads Lima into ~/.neo/homevm, creates the VM, adds the LaunchAgent
        that keeps it up across sleep and reboot). About 2 minutes the first
        time."""
        code, out = _ship_assets(self._call, ("homevm.sh", "neo-vm.yaml"),
                                 "chmod 700 homevm.sh && ./homevm.sh install", 900)
        last = _last_json(out)
        if code != 0 or not last or not last.get("ok"):
            raise HomeVMError(f"install on {self.label}: "
                              f"{(last or {}).get('msg') or out.strip()[-400:]}")
        return last


# Neo Desktop logs the first 120 characters of every command it runs. A
# command carrying typed text opens with this comment line, so that log shows
# what the command is and never a character of what was typed.
_WITHHELD = ("# neo home VM: typed text is withheld from logs "
             + "." * 80 + "\n")


_ASSET_DIR = "mkdir -p ~/.neo/homevm && cd ~/.neo/homevm && "
_ASSET_STAGE = ".neo-assets.b64"
ASSET_CHUNK = 6000   # base64 chars per staging command (under device_control.MAX_CMD_LEN)


def _ship_assets(call, names: tuple[str, ...], then: str,
                 timeout: int) -> tuple[int | None, str]:
    """Unpack ``asset_tarball(names)`` into ~/.neo/homevm on the Mac, then
    run ``then`` there; returns that last command's (code, out).

    One terminal command carries at most ``device_control.MAX_CMD_LEN``
    characters (enqueue refuses more). A blob that fits rides one command;
    a bigger one (homevm.sh grew past it with the watchdog + resources verbs)
    is staged in ASSET_CHUNK pieces into a file and unpacked by a
    final command, so nothing ever silently stops updating."""
    from neo.core.device_control import MAX_CMD_LEN
    blob = base64.b64encode(asset_tarball(names)).decode()
    one = (_ASSET_DIR + f"printf %s {shlex.quote(blob)} | base64 -D | tar -xzf - && " + then)
    if len(one) <= MAX_CMD_LEN:
        return call(one, timeout)
    for i in range(0, len(blob), ASSET_CHUNK):
        part = blob[i:i + ASSET_CHUNK]
        code, out = call(_ASSET_DIR + f"printf %s {shlex.quote(part)} "
                         f"{'>' if i == 0 else '>>'} {_ASSET_STAGE}", 60)
        if code != 0:
            return code, out
    return call(_ASSET_DIR + f"cat {_ASSET_STAGE} | base64 -D | tar -xzf - && "
                f"rm -f {_ASSET_STAGE} && " + then, timeout)


def asset_tarball(names: tuple[str, ...] = ("homevm.sh", "neo-vm.yaml")) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in names:
            data = (ASSETS / name).read_bytes()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(data), 0o700, 0
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _last_json(out: str) -> dict | None:
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _unknown_verb(last: dict | None) -> bool:
    """homevm.sh's catch-all answer: the script on the Mac has no such verb."""
    return bool(last) and not last.get("ok") and last.get("step") == "usage" \
        and str(last.get("msg") or "").startswith("unknown:")


def _clamp(v: Any, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def _xy(x: Any, y: Any) -> tuple[int, int]:
    return _clamp(x, 0, SCREEN[0] - 1), _clamp(y, 0, SCREEN[1] - 1)


def _key(k: str) -> str:
    """One xdotool keysym chord ("ctrl+l", "Return"). Claude's computer tool
    already speaks xdotool names; a few common spellings are mapped."""
    k = str(k).strip()
    parts = [_KEYMAP.get(p.lower(), p) for p in k.split("+")]
    k = "+".join(parts)
    if not _KEY_RE.match(k):
        raise ValueError(f"bad key {k!r}")
    return k


_KEYMAP = {"enter": "Return", "return": "Return", "esc": "Escape",
           "escape": "Escape", "tab": "Tab", "backspace": "BackSpace",
           "delete": "Delete", "space": "space", "cmd": "super",
           "command": "super", "meta": "super", "win": "super",
           "pageup": "Page_Up", "pagedown": "Page_Down", "up": "Up",
           "down": "Down", "left": "Left", "right": "Right",
           "home": "Home", "end": "End", "control": "ctrl"}


# --------------------------------------------------------------------------
# resolving an app run's VM
# --------------------------------------------------------------------------

def for_run(requester: str | None, spec: dict, device_id: str | None = None,
            task_number: int | None = None) -> tuple[HomeVM | None, str | None]:
    """``(vm, None)`` or ``(None, why)`` for an app holding ``home_vm``.

    The record's ``device`` wins when it names one (the VM lives on one Mac,
    with that Mac's sign-ins). Without one, the requester's own VM pool picks
    the Mac that last worked (``vm_pool``). The requester must OWN the device:
    the terminal runs as the device's user, and a shared device never lends
    its owner's shell. Taking turns with other holders is not decided here:
    the run waits in the VM's queue (``vm_lease.ConnectionTurn``)
    instead of being refused because someone else holds it right now."""
    from neo.domain.app_runner import pinned_device
    ref = pinned_device(spec, device_id)
    if not ref:
        # No device on the record: the requester's VM pool picks (their own
        # Macs only, the one that last worked first — neo/domain/vm_pool.py).
        try:
            from neo.domain import vm_pool
            pool = vm_pool.devices(requester)
        except Exception:  # noqa: BLE001
            log.warning("home_vm: pool lookup failed", exc_info=True)
            pool = []
        ref = pool[0]["device_id"] if pool else None
    if not ref:
        return None, ("this app drives the browser in the home VM on one of your "
                      "Macs, and none of your devices runs one (Neo Desktop with "
                      "Terminal on), nor does the record name a `device`")
    try:
        from neo.core import devices as dv
        d = dv.find_device(requester, ref)
    except Exception:  # noqa: BLE001
        log.warning("home_vm: device lookup failed", exc_info=True)
        d = None
    if not d:
        return None, f"no device {ref!r} is paired and visible to {requester}"
    who = (requester or "").strip().lower()
    if not who or (d.get("owner_email") or "").strip().lower() != who:
        return None, (f"{d.get('label') or ref} is not yours — the home VM runs "
                      "on the owner's own Mac only")
    return HomeVM(d["device_id"], who, task_number=task_number,
                  label=d.get("label")), None


# --------------------------------------------------------------------------
# the computer-use loop (server side: the model key never enters a sandbox)
# --------------------------------------------------------------------------

PILOT_SYSTEM = (
    "You are operating a Chromium browser in a Linux VM on the user's own "
    "computer through screenshots and mouse/keyboard actions. Do exactly the "
    "goal you are given and nothing else. Never type a password, a one-time "
    "code or payment details, never accept terms or buy anything, never send "
    "or delete anything unless the goal says so explicitly. If the page asks "
    "for a password, a code, a CAPTCHA or any consent you were not given, "
    "stop and say NEEDS_HUMAN followed by what is on screen. When the goal is "
    "met, stop and report the result in one short paragraph.")


class ModelView:
    """The screen as the model sees it. Frames are always the whole display;
    if its long edge exceeds MODEL_MAX_EDGE they are scaled down for the model
    (the toolset does not downscale) and the model's coordinates are mapped
    back to screen pixels. At the VM's 1440x900 this is 1:1."""

    def __init__(self, screen: tuple[int, int] = SCREEN):
        self.screen = screen
        self.scale = min(1.0, MODEL_MAX_EDGE / max(screen))

    def image(self, jpeg: bytes) -> bytes:
        if self.scale >= 1.0:
            return jpeg
        from PIL import Image
        im = Image.open(io.BytesIO(jpeg))
        w, h = round(im.width * self.scale), round(im.height * self.scale)
        out = io.BytesIO()
        im.convert("RGB").resize((w, h), Image.LANCZOS).save(out, "JPEG", quality=75)
        return out.getvalue()

    def to_screen(self, x: Any, y: Any) -> tuple[int, int]:
        if self.scale >= 1.0:
            return int(x), int(y)
        return round(int(x) / self.scale), round(int(y) / self.scale)

    def to_model(self, x: int, y: int) -> tuple[int, int]:
        return (x, y) if self.scale >= 1.0 else (round(x * self.scale), round(y * self.scale))


def jpeg_size(jpeg: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF marker, without decoding it."""
    i = 2
    while i + 9 < len(jpeg):
        if jpeg[i] != 0xFF:
            return None
        marker = jpeg[i + 1]
        seg = int.from_bytes(jpeg[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return (int.from_bytes(jpeg[i + 7:i + 9], "big"),
                    int.from_bytes(jpeg[i + 5:i + 7], "big"))
        i += 2 + seg
    return None


def pilot(vm: HomeVM, goal: str, *, requester: str | None,
          max_steps: int = 30, create: Callable[..., Any] | None = None,
          effort: str = "high",
          interrupt: Callable[[], str | None] | None = None) -> dict:
    """Drive the VM toward ``goal`` with Claude's computer toolset.

    Returns ``{"ok", "text", "steps", "needs_human"}``. ``create(**kwargs)``
    is the Messages call (injectable for tests); by default it goes through
    neo.core.intelligence so the spend is ledgered to the requester's payer.
    ``interrupt()`` is asked before every model turn (a step boundary); a
    reason stops the run there with ``yielded`` set (a background
    connection giving the VM to a live session).
    """
    max_steps = _clamp(max_steps, 1, PILOT_MAX_STEPS)
    if create is None:
        create = _default_create(requester)
    tools = [{"type": TOOLSET, "configs": {"zoom": {"enabled": False}}}]
    view = ModelView()
    messages: list[dict] = [{"role": "user", "content": [
        {"type": "text", "text": f"Goal: {goal}"},
        _image_block(view.image(vm.screenshot()))]}]
    steps = 0
    text = ""
    while steps < max_steps:
        why = interrupt() if interrupt else None
        if why:
            return {"ok": False, "text": f"stopped at a step boundary: {why}"[:4000],
                    "steps": steps, "needs_human": False, "yielded": True}
        resp = create(model=pilot_model(), max_tokens=4096, system=PILOT_SYSTEM,
                      tools=tools, messages=messages,
                      thinking={"type": "adaptive"},
                      output_config={"effort": effort})
        content = [_as_dict(b) for b in (_get(resp, "content") or [])]
        messages.append({"role": "assistant", "content": content})
        text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        calls = [b for b in content if b.get("type") == "tool_use"]
        if not calls or _get(resp, "stop_reason") != "tool_use":
            break
        results, failed = [], False
        for c in calls:
            steps += 1
            if failed:
                results.append(_result(c, [{"type": "text", "text":
                    "Not executed: an earlier computer action in this turn failed."}],
                    error=True))
                continue
            try:
                out = _act(vm, c.get("name", ""), c.get("input") or {}, view)
                results.append(_result(c, out))
            except (HomeVMError, ValueError, TypeError) as e:
                failed = True
                results.append(_result(c, [{"type": "text", "text": str(e)[:500]}],
                                       error=True))
        messages.append({"role": "user", "content": results})
    return {"ok": "NEEDS_HUMAN" not in text, "text": text.strip()[:4000],
            "steps": steps, "needs_human": "NEEDS_HUMAN" in text}


def _act(vm: HomeVM, name: str, inp: dict, view: "ModelView | None" = None) -> list[dict]:
    """One computer-toolset member → one VM verb. Returns tool_result content.
    Coordinates arrive in screenshot (model) pixels; ``view`` maps them."""
    view = view or ModelView()
    ok = [{"type": "text", "text": "OK"}]
    coord = inp.get("coordinate")
    if coord:
        coord = view.to_screen(*coord)
    clicks = {"left_click": (1, 1), "right_click": (1, 3), "middle_click": (1, 2),
              "double_click": (2, 1), "triple_click": (3, 1)}
    if name == "screenshot":
        return [_image_block(view.image(vm.screenshot()))]
    if name in clicks:
        n, btn = clicks[name]
        x, y = coord if coord else vm.cursor()
        vm.click(x, y, n, btn, inp.get("text") or "")
        return ok
    if name == "left_click_drag":
        vm.drag(*view.to_screen(*inp["start_coordinate"]), *coord)
        return ok
    if name == "mouse_move":
        vm.move(*coord)
        return ok
    if name == "left_mouse_down":
        vm.mouse_down()
        return ok
    if name == "left_mouse_up":
        vm.mouse_up()
        return ok
    if name == "cursor_position":
        x, y = view.to_model(*vm.cursor())
        return [{"type": "text", "text": f"X={x},Y={y}"}]
    if name == "type":
        vm.type(inp.get("text") or "")
        return ok
    if name == "key":
        for _ in range(_clamp(inp.get("repeat") or 1, 1, 100)):
            vm.key(inp.get("text") or "")
        return ok
    if name == "hold_key":
        vm.key(inp.get("text") or "")      # xdotool has no timed hold over a terminal hop
        return ok
    if name == "scroll":
        d = inp.get("scroll_direction")
        if d not in ("up", "down"):
            raise ValueError(f"scroll {d!r} is not supported in the VM (up/down only)")
        if coord:
            vm.move(*coord)
        vm.scroll(d, inp.get("scroll_amount") or 3)
        return ok
    if name == "wait":
        time.sleep(min(float(inp.get("duration") or 1), 10))
        return ok
    raise ValueError(f"unsupported computer action {name!r}")


def _result(call: dict, content: list[dict], error: bool = False) -> dict:
    r = {"type": "tool_result", "tool_use_id": call.get("id"),
         "toolset_name": "computer", "content": content}
    if error:
        r["is_error"] = True
    return r


def _image_block(jpeg: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(jpeg).decode()}}


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _as_dict(block: Any) -> dict:
    if isinstance(block, dict):
        return block
    dump = getattr(block, "model_dump", None)
    return dump(exclude_none=True) if dump else dict(vars(block))


def _default_create(requester: str | None) -> Callable[..., Any]:
    from neo.core import intelligence as intel
    cli, dec = intel._cached("sync", 180.0, requester)
    if cli is None:
        raise HomeVMError(f"no Claude payer is authorised for {requester}: "
                          f"{getattr(dec, 'reason', 'refused')}")

    def create(**kwargs):
        try:
            return intel._create(cli, dec, "home_vm_pilot", kwargs["model"],
                                 kwargs, timeout=180.0)
        except Exception as e:  # noqa: BLE001 - re-raised as a readable error
            status = getattr(e, "status_code", None)
            if status is None:
                raise
            body = getattr(e, "body", None)
            err = body.get("error") if isinstance(body, dict) else None
            kind = (err.get("type") if isinstance(err, dict) else None) or type(e).__name__
            raise HomeVMError(f"pilot model call refused: {status} {kind}") from e
    return create


# --------------------------------------------------------------------------
# the sandbox's door
# --------------------------------------------------------------------------

class VmRelay:
    """Loopback HTTP door from an app sandbox to ONE home VM.

    ``POST /<verb>`` with a JSON body; answers JSON. The verb list is fixed
    and every argument is re-validated by ``HomeVM``. The sandbox gets this
    URL and nothing else: no device id, no terminal, no model key.
    ``open`` is limited to the run's egress domains (what the app record
    declared), and ``pilot`` runs the model loop here, on the server side.

    ``VmRelay(None)`` is a no-op with an empty ``url``."""

    VERBS = ("status", "screenshot", "click", "drag", "move", "type", "key",
             "scroll", "open", "pilot", "session")

    def __init__(self, vm: HomeVM | None, host: str = "127.0.0.1", *,
                 domains: set[str] | None = None, requester: str | None = None,
                 pilot_fn: Callable[..., dict] | None = None,
                 profile: str | None = None, app: str | None = None,
                 start_url: str | None = None, turn: Any = None):
        self.vm, self.host = vm, host
        self.domains = {d.lower() for d in (domains or set())}
        self.requester = requester
        self._pilot = pilot_fn or pilot
        # The record's vm_profile. Set -> every step first brings
        # a window of THAT Chromium profile to the front (opening one at
        # start_url, or at the first `open`, when none exists), so the run
        # works in its own cookie jar whatever another thread left in front.
        # None -> the legacy front-window behaviour, unchanged.
        self.profile, self.app, self.start_url = profile, app, start_url
        self._wid: str | None = None
        # The run's vm_lease.ConnectionTurn. Every verb is a step
        # boundary: yield to a live session there, never mid-step.
        self.turn = turn
        self.needs_signin: dict | None = None
        self.url = ""
        self._srv = None

    def __enter__(self) -> "VmRelay":
        if self.vm is None:
            return self
        from neo.domain.app_egress_proxy import _Server
        relay = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_POST(self):          # noqa: N802
                verb = self.path.strip("/")
                try:
                    n = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    out = relay.call(verb, body if isinstance(body, dict) else {})
                    code = 200
                except VmBusy as e:
                    # Waiting for the VM back outlasted one call: the harness
                    # retries 423 (the queue keeps its place meanwhile).
                    out, code = {"ok": False, "error": str(e)[:1000], "busy": True}, 423
                except (HomeVMError, ValueError, TypeError, KeyError) as e:
                    out, code = {"ok": False, "error": str(e)[:1000]}, 400
                except Exception as e:  # noqa: BLE001 - never hang up on the sandbox
                    # An uncaught error used to escape the handler and drop the
                    # socket: the app saw RemoteDisconnected and never the cause
                    # (a seat 429 from the pilot's model call).
                    log.warning("home_vm relay %s failed", verb, exc_info=True)
                    out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:900]}"}
                    code = 502
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._srv = _Server((self.host, 0), _H)
        self.url = f"http://{self.host}:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True,
                         name="home-vm-relay").start()
        return self

    def __exit__(self, *exc) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()

    def _front(self, open_url: str | None = None) -> dict | None:
        """Put this run's profile window in front. Returns the open result
        when ``open_url`` was used to create a new window (the navigation is
        then already done), else None."""
        from neo.domain import vm_windows
        vm = self.vm
        if self._wid:
            try:
                vm_windows.focus(vm, self._wid)
                return None
            except HomeVMError:
                self._wid = None          # closed under us: find or open another
        rows = [w for w in vm_windows.list_windows(vm) if w.get("profile") == self.profile]
        if rows:
            w = next((r for r in rows if r["active"]), rows[0])
            vm_windows.focus(vm, w["id"], force=not w["active"])
            self._wid = w["id"]
            return None
        url = open_url or self.start_url
        if not url:
            raise HomeVMError(f"no window of profile {self.profile!r} is open yet: "
                              "call open with a URL first")
        self._wid = vm_windows.new_window(vm, url, self.profile)
        return {"ok": True, "step": "open", "msg": url} if open_url else None

    def call(self, verb: str, a: dict) -> dict:
        vm = self.vm
        if vm is None or verb not in self.VERBS:
            raise ValueError(f"unknown verb {verb!r}")
        if verb == "session":
            return self._session(a)
        if self.turn is not None and verb != "status":
            from neo.domain import vm_lease
            try:
                self.turn.step()
            except vm_lease.LeaseBusy as e:
                raise VmBusy(f"the home VM is {e}") from None
        if verb == "open":
            url = str(a["url"])
            if not self._allowed(url):
                raise ValueError(f"{url[:120]} is outside this app's domains "
                                 f"({sorted(self.domains) or 'none declared'})")
            from neo.domain import vm_profiles
            if vm_profiles.is_signin(url):
                if self.profile:
                    prof = self.profile
                else:
                    from neo.domain import vm_windows
                    prof = vm_windows.window_profile(vm) or vm_profiles.DEFAULT
                try:
                    vm_profiles.check_signin(prof, url, requester=self.requester,
                                             app=self.app)
                except vm_profiles.ProfileRefused as e:
                    raise ValueError(str(e)) from None
            if self.profile:
                done = self._front(open_url=url)
                if done:
                    return done
            return vm.open(url)
        if self.profile and verb != "status":
            self._front()
        if verb == "screenshot":
            return {"ok": True, "jpeg_b64": base64.b64encode(vm.screenshot()).decode()}
        if verb == "status":
            return vm.status()
        if verb == "click":
            return vm.click(a["x"], a["y"], int(a.get("count", 1)),
                            int(a.get("button", 1)), str(a.get("mods") or ""))
        if verb == "drag":
            return vm.drag(a["x1"], a["y1"], a["x2"], a["y2"])
        if verb == "move":
            return vm.move(a["x"], a["y"])
        if verb == "type":
            return vm.type(str(a["text"]))
        if verb == "key":
            keys = a["keys"] if isinstance(a.get("keys"), list) else [a["keys"]]
            return vm.key(*[str(k) for k in keys][:10])
        if verb == "scroll":
            return vm.scroll(str(a["direction"]), int(a.get("amount", 3)))
        # pilot
        kw = {"interrupt": self.turn.yield_reason} if self.turn is not None else {}
        return self._pilot(vm, str(a["goal"])[:4000], requester=self.requester,
                           max_steps=int(a.get("max_steps", 30)), **kw)

    def _session(self, a: dict) -> dict:
        """``{"state": "ok"|"needs_signin", "detail"?}``: the script says
        whether this connection's VM profile is signed in. Recorded per
        connection + profile (vm_lease.note_session); needs_signin comes back
        with the CONNECT_CARD payload and is surfaced on the run."""
        from neo.domain import vm_lease
        st = str(a.get("state") or "")
        if st not in ("ok", "needs_signin"):
            raise ValueError("state must be 'ok' or 'needs_signin'")
        if not self.app:
            raise ValueError("session health needs a connection")
        row = vm_lease.note_session(self.vm.device_id, self.vm.requester, self.app,
                                    self.profile, st == "ok", str(a.get("detail") or ""))
        if st == "ok":
            self.needs_signin = None
            return {"ok": True, "recorded": "ok"}
        self.needs_signin = vm_lease.connect_card(row)
        return {"ok": True, "recorded": "needs_signin", "connect_card": self.needs_signin}

    def _allowed(self, url: str) -> bool:
        from urllib.parse import urlsplit
        host = (urlsplit(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)


# --------------------------------------------------------------------------
# the pane: the VM as a tab in the right-pane browser
# --------------------------------------------------------------------------
#
# Avery: "give me a way to control the vm in the same browser panes we already
# use like another tab". The pane polls ``FrameStream`` for the newest JPEG
# and posts clicks, keys, scrolls and typing to the same verbs a pilot uses.
#
# WHY SCREENSHOTS OVER THE TERMINAL, NOT A VNC RELAY. The VM already has VNC,
# but it answers on the Mac's loopback only, and reaching it from here means
# a new tunnel in Neo Desktop: a desktop release, a new listener for a
# remote-control protocol, and a VNC client in the web app. The terminal
# path needs none of that. Its cost was delivery latency (the device
# long-poll re-read its queue once a second); with the in-process wake in
# device_control a frame is one round trip, ~0.3s, so the pane runs at
# roughly 2-4 frames a second, which is enough to drive a browser. A relay
# is the upgrade if anyone needs video-rate motion.
#
# UPDATE: that upgrade is the in-VM agent (home_vm_link). It is
# still screenshots, not VNC: the same full-display JPEGs and xdotool verbs,
# carried over one persistent WebSocket the VM dials out on, so no new
# listener opens on the Mac and no desktop release is needed. With it the
# frame loop paces at FRAME_MIN_GAP_AGENT; the terminal remains the fallback.
#
# OWNER ONLY. The terminal runs as the device's user, so the VM is driven by
# the device's OWNER and nobody else: not a person the device is shared
# with, not a super admin.

FRAME_IDLE_SECS = 15.0     # the loop stops this long after the last viewer
FRAME_MIN_GAP = 0.25       # at most ~4 frames a second over the terminal
FRAME_MIN_GAP_AGENT = 0.1  # up to ~10 over the agent link (a shot is the floor)
FRAME_YIELD = 0.05         # let a waiting click take the display lock
_VMS: dict[str, HomeVM] = {}
_STREAMS: dict[str, "FrameStream"] = {}
_REG_LOCK = threading.Lock()


NO_SUCH_DEVICE = "no such device"
# A lookup that RAISED: the device may well exist; the read did
# not finish. Routes map this to 503 so a pane click retries instead of
# reporting a 404 for a device that is right there.
LOOKUP_FAILED = "device lookup failed, try again"
# sqlite3.OperationalError texts that clear on their own: another
# connection's DDL ("schema has changed") or a writer holding the file.
_TRANSIENT_DB_ERRORS = ("schema has changed", "database is locked",
                        "database table is locked")
LOOKUP_RETRY_DELAYS = (0.05, 0.15, 0.4)


def _is_transient_db_error(e: BaseException) -> bool:
    import sqlite3
    return (isinstance(e, sqlite3.OperationalError)
            and any(m in str(e).lower() for m in _TRANSIENT_DB_ERRORS))


def _find_device_retrying(who: str, device_id: str) -> dict[str, Any] | None:
    """``devices.find_device``, retried briefly on a transient SQLite error.
    Anything else, or a transient error that outlasts the retries, raises."""
    from neo.core import devices as dv
    for delay in (*LOOKUP_RETRY_DELAYS, None):
        try:
            return dv.find_device(who, device_id)
        except Exception as e:  # noqa: BLE001
            if delay is None or not _is_transient_db_error(e):
                raise
            log.info("home_vm: device lookup hit %r; retrying in %.2fs", str(e), delay)
            time.sleep(delay)
    return None  # unreachable


def owned_vm(requester: str | None, device_id: str) -> tuple[HomeVM | None, str | None]:
    """``(vm, None)`` when ``requester`` OWNS ``device_id`` and its terminal
    is on; else ``(None, why)``. One shared ``HomeVM`` per device, so the
    pane's frames and clicks take turns on the same display lock."""
    who = (requester or "").strip().lower()
    if not who:
        return None, NO_SUCH_DEVICE
    try:
        d = _find_device_retrying(who, device_id)
    except Exception:  # noqa: BLE001 - a failed READ is not an absent device
        log.warning("home_vm: device lookup failed", exc_info=True)
        return None, LOOKUP_FAILED
    if not d or d.get("device_id") != device_id:
        return None, NO_SUCH_DEVICE
    if (d.get("owner_email") or "").strip().lower() != who:
        return None, "the home VM is driven by its device's owner only"
    from neo.core import device_control as dc
    if not dc.allowed(device_id, "terminal"):
        return None, ("Terminal is off for this device. Turn it on in "
                      "Settings > My devices to reach its home VM.")
    with _REG_LOCK:
        vm = _VMS.get(device_id)
        if vm is None or vm.requester != who:
            vm = _VMS[device_id] = HomeVM(device_id, who, label=d.get("label"))
    return vm, None


def vm_devices(requester: str | None) -> list[dict[str, Any]]:
    """The requester's OWN devices that run a home VM: terminal on, and the
    VM script has answered there before. Cheap enough for a pane open."""
    who = (requester or "").strip().lower()
    if not who:
        return []
    from neo.core import device_control as dc
    from neo.core import devices as dv
    mine = [d for d in dv.visible_devices(who)
            if (d.get("owner_email") or "").strip().lower() == who]
    if not mine:
        return []
    conn = dc._conn()  # noqa: SLF001 - same DB as the command queue
    try:
        ids = {r[0] for r in conn.execute(
            "SELECT DISTINCT device_id FROM device_commands WHERE status = 'done'"
            " AND command LIKE '%.neo/homevm/homevm.sh%'").fetchall()}
    finally:
        conn.close()
    return [{"device_id": d["device_id"], "label": d.get("label") or d["device_id"],
             "screen": list(SCREEN)}
            for d in mine if d["device_id"] in ids and dc.allowed(d["device_id"], "terminal")]


class FrameStream:
    """The newest screen frame of one VM, kept fresh while anyone looks.

    One loop per device however many panes are open on it. ``touch()`` is
    called on every frame request and (re)starts the loop; the loop ends
    ``FRAME_IDLE_SECS`` after the last one, so a closed tab stops costing
    the Mac anything."""

    def __init__(self, vm: HomeVM):
        self.vm = vm
        self.seq = 0
        self.jpeg = b""
        self.error = ""
        self.at = 0.0
        self._seen = time.monotonic()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def touch(self) -> None:
        self._seen = time.monotonic()
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True,
                                                name=f"home-vm-frames-{self.vm.device_id}")
                self._thread.start()
                log.info("home_vm pane: frames on for %s (%s)", self.vm.label,
                         self.vm.requester)

    def snapshot(self) -> tuple[int, bytes, str]:
        return self.seq, self.jpeg, self.error

    def _loop(self) -> None:
        while time.monotonic() - self._seen < FRAME_IDLE_SECS:
            t0 = time.monotonic()
            try:
                jpeg = self.vm.screenshot(frame=True)
                self.jpeg, self.error, self.at = jpeg, "", time.time()
                self.seq += 1
            except HomeVMError as e:
                self.error = str(e)[:300]
                self.seq += 1
                time.sleep(2.0)
            except Exception as e:  # noqa: BLE001 - the loop must not die silently
                log.warning("home_vm pane frame failed", exc_info=True)
                self.error = f"{type(e).__name__}: {str(e)[:200]}"
                self.seq += 1
                time.sleep(2.0)
            gap = FRAME_MIN_GAP_AGENT if self.vm.last_via == "agent" else FRAME_MIN_GAP
            time.sleep(max(FRAME_YIELD, gap - (time.monotonic() - t0)))
        log.info("home_vm pane: frames off for %s (idle)", self.vm.label)


def frame_stream(vm: HomeVM) -> FrameStream:
    with _REG_LOCK:
        st = _STREAMS.get(vm.device_id)
        if st is None or st.vm is not vm:
            st = _STREAMS[vm.device_id] = FrameStream(vm)
    return st


# Pane keys arrive as browser KeyboardEvent.key names; the VM speaks xdotool.
PANE_KEYS = {
    "Enter": "Return", "Backspace": "BackSpace", "Tab": "Tab", "Escape": "Escape",
    "Delete": "Delete", "ArrowLeft": "Left", "ArrowRight": "Right",
    "ArrowUp": "Up", "ArrowDown": "Down", "Home": "Home", "End": "End",
    "PageUp": "Page_Up", "PageDown": "Page_Down", " ": "space", "Insert": "Insert",
    **{f"F{n}": f"F{n}" for n in range(1, 13)},
    # Punctuation, for chords (ctrl+/, ctrl+shift+t's neighbours, alt+.):
    # each maps to its fixed X keysym NAME, so nothing typed is ever passed
    # through to xdotool as a string. Plain punctuation is typed, not keyed.
    "/": "slash", "\\": "backslash", ".": "period", ",": "comma", ";": "semicolon",
    "'": "apostrophe", "`": "grave", "-": "minus", "=": "equal",
    "[": "bracketleft", "]": "bracketright", "?": "question", "!": "exclam",
    "@": "at", "#": "numbersign", "$": "dollar", "%": "percent",
    "^": "asciicircum", "&": "ampersand", "*": "asterisk", "(": "parenleft",
    ")": "parenright", "_": "underscore", "+": "plus", "{": "braceleft",
    "}": "braceright", "|": "bar", ":": "colon", '"': "quotedbl", "<": "less",
    ">": "greater", "~": "asciitilde",
}
PANE_INPUTS = ("click", "drag", "move", "down", "up", "key", "type", "scroll", "open",
               "clip_set", "clip_get")
CLIP_COPY_WAIT = 0.25   # after ctrl+c, before reading: let the app hand it over

# A long press holds the VM's left button between "down" and "up" (
# "a long press here translate into a long press on vm"). The pane always
# sends "up" (release, cancel, lost capture, hidden tab, unmount), but a tab
# that dies mid-hold must not leave the VM's button stuck: if no "up" lands
# within HOLD_MAX_SECS of a "down", the server lets go itself.
HOLD_MAX_SECS = 30.0
_HOLDS: dict[str, threading.Timer] = {}
_HOLDS_LOCK = threading.Lock()


def _hold_disarm(vm: HomeVM) -> None:
    with _HOLDS_LOCK:
        t = _HOLDS.pop(vm.device_id, None)
    if t is not None:
        t.cancel()


def _hold_arm(vm: HomeVM) -> None:
    def _release() -> None:
        with _HOLDS_LOCK:
            if _HOLDS.get(vm.device_id) is not t:
                return
            _HOLDS.pop(vm.device_id, None)
        log.info("home_vm pane: no 'up' %ss after 'down' on %s; releasing",
                 HOLD_MAX_SECS, vm.label)
        try:
            vm.mouse_up()
        except Exception:  # noqa: BLE001 - best effort; the next up retries
            log.warning("home_vm pane: auto-release failed on %s", vm.label)

    t = threading.Timer(HOLD_MAX_SECS, _release)
    t.daemon = True
    with _HOLDS_LOCK:
        old = _HOLDS.pop(vm.device_id, None)
        _HOLDS[vm.device_id] = t
    if old is not None:
        old.cancel()
    t.start()


def pane_input(vm: HomeVM, body: dict) -> dict:
    """One input from the pane → one VM verb. Returns the verb's JSON with
    any echo of typed text removed (only ever a length comes back)."""
    kind = str(body.get("kind") or "")
    if kind == "click":
        return vm.click(int(body["x"]), int(body["y"]), int(body.get("count") or 1),
                        int(body.get("button") or 1), _pane_mods(body.get("mods")))
    if kind == "drag":
        return vm.drag(int(body["x1"]), int(body["y1"]), int(body["x2"]), int(body["y2"]))
    if kind == "move":
        return vm.move(int(body["x"]), int(body["y"]))
    if kind == "down":
        if int(body.get("button") or 1) != 1:
            raise ValueError("a long press holds the left button only")
        out = vm.press(int(body["x"]), int(body["y"]))
        _hold_arm(vm)
        return out
    if kind == "up":
        out = vm.release(int(body["x"]), int(body["y"]))
        _hold_disarm(vm)   # only once it let go: a failed up keeps the guard
        return out
    if kind == "key":
        k = str(body.get("key") or "")
        base = PANE_KEYS.get(k) or (k if len(k) == 1 and k.isalnum() else "")
        if not base:
            raise ValueError(f"unsupported key {k[:20]!r}")
        mods = _pane_mods(body.get("mods"))
        return vm.key(f"{mods}+{base}" if mods else base)
    if kind == "type":
        text = body.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("type needs text")
        out = vm.type(text)
        return {"ok": bool(out.get("ok")), "step": "type", "msg": f"{len(text)} chars"}
    if kind == "scroll":
        return vm.scroll(str(body.get("direction")), int(body.get("amount") or 3))
    if kind == "open":
        return vm.open(str(body.get("url") or ""))
    if kind == "clip_set":
        # Pane → VM. The text is a secret (often a password or a code): only
        # its length comes back, and an error never carries any of it.
        text = body.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("clip_set needs text")
        vm.clip_set(text)
        if body.get("paste", True):
            vm.key("ctrl+v")
        return {"ok": True, "step": "clip_set", "msg": f"{len(text)} chars"}
    if kind == "clip_get":
        # VM → pane. ``copy``: press ctrl+c (or ctrl+x with ``cut``) first,
        # so "Copy from VM" copies the selection rather than an old clip.
        if body.get("copy"):
            vm.key("ctrl+x" if body.get("cut") else "ctrl+c")
            time.sleep(CLIP_COPY_WAIT)
        text = vm.clip_get()
        return {"ok": True, "step": "clip_get", "text": text}
    raise ValueError(f"unknown input {kind[:20]!r}")


def _pane_mods(raw: Any) -> str:
    """Browser modifier flags → an xdotool chord prefix. Cmd on a Mac maps to
    ctrl: the VM is Linux, where ctrl+c / ctrl+v / ctrl+l mean what cmd does."""
    if not raw:
        return ""
    names = raw if isinstance(raw, list) else str(raw).split("+")
    out: list[str] = []
    for n in names:
        n = str(n).strip().lower()
        m = {"ctrl": "ctrl", "control": "ctrl", "meta": "ctrl", "cmd": "ctrl",
             "alt": "alt", "shift": "shift"}.get(n)
        if m and m not in out:
            out.append(m)
    return "+".join(out)


# --- agent-side `neo pane` steps on the home VM tab --------------------------
# The pane's Home VM tab is "homevm" (or "homevm:<device_id>"). A turn's
# `neo pane click/type/key/scroll/paste/copy --tab homevm` lands here instead
# of the page browser. Coordinates are VM pixels (x, y) or fractions (nx, ny).

HOME_VM_TAB = "homevm"


def is_vm_tab(tab: str | None) -> bool:
    t = (tab or "").strip()
    return t == HOME_VM_TAB or t.startswith(HOME_VM_TAB + ":")


def vm_for_tab(requester: str | None, tab: str) -> tuple[HomeVM | None, str | None]:
    """The requester's own VM a ``homevm[:<device>]`` tab names; the first of
    their VM devices when no device is given."""
    dev = tab.partition(":")[2].strip()
    if not dev:
        devs = vm_devices(requester)
        if not devs:
            return None, "no home VM on your devices"
        dev = devs[0]["device_id"]
    return owned_vm(requester, dev)


def _act_xy(body: dict) -> tuple[int, int]:
    if body.get("x") is not None and body.get("y") is not None:
        return _xy(body["x"], body["y"])
    if body.get("nx") is not None and body.get("ny") is not None:
        return _xy(float(body["nx"]) * SCREEN[0], float(body["ny"]) * SCREEN[1])
    raise ValueError("on the home VM, click needs x,y (or nx,ny); selectors do not apply")


def pane_act(vm: HomeVM, body: dict) -> dict:
    """One ``neo pane`` action → the VM. Typed and clipboard text never comes
    back except for ``copy`` (the requester's own clipboard, by request)."""
    action = str(body.get("action") or "")
    if action == "screenshot":
        jpeg = vm.screenshot()
        return {"ok": True, "tab": HOME_VM_TAB, "jpeg_b64": base64.b64encode(jpeg).decode()}
    if action == "click":
        x, y = _act_xy(body)
        return pane_input(vm, {"kind": "click", "x": x, "y": y,
                               "count": body.get("count") or 1, "mods": body.get("mods")})
    if action == "type":
        return pane_input(vm, {"kind": "type", "text": body.get("text")})
    if action == "key":
        raw = str(body.get("key") or "")
        *mods, k = raw.split("+") if "+" in raw and len(raw) > 1 else [raw]
        return pane_input(vm, {"kind": "key", "key": k, "mods": mods})
    if action == "scroll":
        dy = float(body.get("dy") or 0) or 300.0
        direction = "down" if dy > 0 else "up"
        amt = dy
        if body.get("nx") is not None and body.get("ny") is not None:
            x, y = _act_xy(body)
            vm.move(x, y)
        return vm.scroll(direction, _clamp(abs(amt) / 100, 1, 30))
    if action == "goto":
        return pane_input(vm, {"kind": "open", "url": body.get("url")})
    if action in ("back", "forward", "reload"):
        k = {"back": ("ArrowLeft", ["alt"]), "forward": ("ArrowRight", ["alt"]),
             "reload": ("F5", [])}[action]
        return pane_input(vm, {"kind": "key", "key": k[0], "mods": k[1]})
    if action == "paste":
        return pane_input(vm, {"kind": "clip_set", "text": body.get("text"),
                               "paste": not body.get("set_only")})
    if action == "copy":
        return pane_input(vm, {"kind": "clip_get", "copy": not body.get("just"),
                               "cut": bool(body.get("cut"))})
    raise ValueError(f"{action[:20]!r} is not a home VM step (click, type, key, scroll, "
                     "goto, back, forward, reload, paste, copy, screenshot)")
