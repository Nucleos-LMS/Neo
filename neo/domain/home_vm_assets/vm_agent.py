#!/usr/bin/env python3
"""Neo home VM agent: runs INSIDE the VM, holds one WebSocket out to Neo.

Why: neo/domain/home_vm.py, TRANSPORT. Runs xdotool / ImageMagick
on the VM's X display (:1) per request. Must fit one terminal command.

Python stdlib only (Debian's python3), so nothing is installed into the VM.
Config: ~/.neo-vm/agent.env (mode 600) with NEO_AGENT_URL + NEO_AGENT_TOKEN,
written by ``homevm.sh agent``. The token is a per-VM credential minted by
Neo; the device's own bridge secret never enters the VM.

Wire (WebSocket): Neo -> agent  text {"id": n, "op": "<verb>", "args": [...]}
                  agent -> Neo  text {"id": n, "ok": b, "step": s, "msg": m}
                                binary 0x01 + id(uint32 BE) + JPEG  (a shot)
                  both ways     text {"ping": t} / {"pong": t}
The verbs and their arguments are homevm.sh's, one for one.

Sleep/wake: a socket that has heard nothing for DEAD_AFTER seconds (by the
monotonic OR the wall clock, the wall clock jumps across a Mac sleep) is
dropped and redialled with capped backoff. systemd (Restart=always) covers
a crash.

    agent.py            run (the systemd unit)
    agent.py --install  write + (re)start the systemd user unit
    agent.py --bench    time local shots / cursor reads (no input)
"""
import base64
import hashlib
import json
import os
import queue
import random
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

VERSION = "2"
HOME = os.path.expanduser("~")
ENV_FILE = os.path.join(HOME, ".neo-vm", "agent.env")
UNIT = os.path.join(HOME, ".config", "systemd", "user", "neo-agent.service")
X_ENV = dict(os.environ, DISPLAY=os.environ.get("DISPLAY") or ":1")
PING_EVERY = 15.0
DEAD_AFTER = 45.0
BACKOFF_MAX = 10.0
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPS = ("shot", "click", "drag", "move", "mdown", "mup", "where", "type",
       "key", "scroll", "open", "health")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def load_env(path=ENV_FILE):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k and v:
                    out[k] = v
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- websocket

def mask(data, key):
    """RFC 6455 client masking, fast enough for a 300 KB frame in CPython."""
    n = len(data)
    if not n:
        return b""
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def frame(opcode, payload, key=None):
    key = key if key is not None else os.urandom(4)
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    return head + key + mask(payload, key)


def parse(buf):
    """One server frame from ``buf``: ``(fin, opcode, payload, used)`` or None."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    n, i = b1 & 0x7F, 2
    if n == 126:
        if len(buf) < 4:
            return None
        n, i = struct.unpack(">H", buf[2:4])[0], 4
    elif n == 127:
        if len(buf) < 10:
            return None
        n, i = struct.unpack(">Q", buf[2:10])[0], 10
    key = None
    if b1 & 0x80:
        if len(buf) < i + 4:
            return None
        key, i = buf[i:i + 4], i + 4
    if len(buf) < i + n:
        return None
    payload = bytes(buf[i:i + n])
    if key:
        payload = mask(payload, key)
    return bool(b0 & 0x80), b0 & 0x0F, payload, i + n


class WS:
    def __init__(self, url, token, timeout=15.0, sock=None):
        u = urlsplit(url)
        secure = u.scheme == "wss"
        host = u.hostname or ""
        port = u.port or (443 if secure else 80)
        if sock is None:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\nAuthorization: Bearer %s\r\n"
               "User-Agent: neo-vm-agent/%s\r\n\r\n") % (path, u.netloc, key, token, VERSION)
        sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk or len(resp) > 65536:
                raise ConnectionError("handshake: connection closed")
            resp += chunk
        head, rest = resp.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise ConnectionError("handshake refused: " + lines[0][:80])
        want = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
        got = ""
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            if k.strip().lower() == "sec-websocket-accept":
                got = v.strip()
        if got != want:
            raise ConnectionError("handshake: bad Sec-WebSocket-Accept")
        self.sock, self.buf = sock, bytearray(rest)
        self.wlock = threading.Lock()
        self._frag_op, self._frag = 0, bytearray()

    def send(self, opcode, payload):
        data = frame(opcode, payload)
        with self.wlock:
            self.sock.sendall(data)

    def send_json(self, obj):
        self.send(1, json.dumps(obj, separators=(",", ":")).encode())

    def recv(self):
        """``(opcode, payload)`` of the next whole message; None on a read
        timeout (the caller checks liveness and comes back)."""
        while True:
            f = parse(self.buf)
            if f is not None:
                fin, op, payload, used = f
                del self.buf[:used]
                if op == 9:
                    self.send(10, payload)
                    continue
                if op == 10:
                    return 10, payload
                if op == 8:
                    raise ConnectionError("closed by server")
                if op == 0:
                    self._frag += payload
                    if not fin:
                        continue
                    op, payload = self._frag_op, bytes(self._frag)
                    self._frag_op, self._frag = 0, bytearray()
                    return op, payload
                if not fin:
                    self._frag_op, self._frag = op, bytearray(payload)
                    continue
                return op, payload
            try:
                chunk = self.sock.recv(262144)
            except (socket.timeout, ssl.SSLWantReadError):
                return None
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk

    def close(self):
        try:
            self.send(8, b"")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- the verbs

def _int(v, lo, hi):
    return max(lo, min(hi, int(v)))


def _keyname(k):
    k = str(k)
    if not k or len(k) > 40 or not all(c.isalnum() or c in "_+-" for c in k):
        raise ValueError("bad key %r" % k[:40])
    return k


def _x(*args, capture=False, timeout=30):
    p = subprocess.run(args, env=X_ENV, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                           or "%s exit %d" % (args[0], p.returncode))
    return p.stdout if capture else b""


def screen_size():
    try:
        w, h = _x("xdotool", "getdisplaygeometry", capture=True, timeout=5).split()
        return [int(w), int(h)]
    except Exception:  # noqa: BLE001
        return None


def health_line(mi="/proc/meminfo", la="/proc/loadavg"):
    m = {k: int(v.split()[0]) for k, v in (ln.split(":", 1) for ln in open(mi))}.get
    try:
        w = len(_x("xdotool", "search", "--onlyvisible", "--class", "chromium", capture=True).split())
    except Exception:  # noqa: BLE001
        w = 0
    return "total_kb=%d avail_kb=%d swap_used_kb=%d windows=%d cpus=%d load=%s" % (
        m("MemTotal", 0), m("MemAvailable", 0), m("SwapTotal", 0) - m("SwapFree", 0),
        w, os.cpu_count() or 0, open(la).read().split()[0])


def run_op(op, args):
    """One verb -> ``(step, msg, jpeg_or_None)``; raises on failure."""
    a = [str(x) for x in (args or [])]
    if op == "shot":
        # The ROOT window: the whole X display at native size, never a crop.
        jpeg = _x("import", "-silent", "-window", "root", "-quality", "70", "jpeg:-",
                  capture=True)
        return "shot", "%d bytes" % len(jpeg), jpeg
    if op == "click":
        x, y = _int(a[0], 0, 16383), _int(a[1], 0, 16383)
        n = _int(a[2], 1, 3) if len(a) > 2 else 1
        btn = _int(a[3], 1, 3) if len(a) > 3 else 1
        mods = [_keyname(m) for m in (a[4].split("+") if len(a) > 4 and a[4] else []) if m]
        cmd = ["xdotool", "mousemove", "--sync", str(x), str(y)]
        for m in mods:
            cmd += ["keydown", m]
        cmd += ["click", "--repeat", str(n), "--delay", "80", str(btn)]
        for m in mods:
            cmd += ["keyup", m]
        _x(*cmd)
        return "click", "%d,%d" % (x, y), None
    if op == "drag":
        p = [str(_int(v, 0, 16383)) for v in a[:4]]
        _x("xdotool", "mousemove", "--sync", p[0], p[1], "mousedown", "1",
           "mousemove", "--sync", p[2], p[3], "mouseup", "1")
        return "drag", "%s,%s>%s,%s" % tuple(p), None
    if op == "move":
        x, y = _int(a[0], 0, 16383), _int(a[1], 0, 16383)
        _x("xdotool", "mousemove", "--sync", str(x), str(y))
        return "move", "%d,%d" % (x, y), None
    if op == "mdown":
        _x("xdotool", "mousedown", "1")
        return "mdown", "ok", None
    if op == "mup":
        _x("xdotool", "mouseup", "1")
        return "mup", "ok", None
    if op == "where":
        out = _x("xdotool", "getmouselocation", "--shell", capture=True).decode()
        return "where", " ".join(out.split()), None
    if op == "type":
        text = base64.b64decode(a[0]).decode("utf-8")
        _x("xdotool", "type", "--delay", "45", "--", text, timeout=300)
        return "type", "%d chars" % len(text), None   # never the text itself
    if op == "key":
        keys = [_keyname(k) for k in a[:20]]
        if not keys:
            raise ValueError("key needs a key")
        _x("xdotool", "key", "--delay", "60", *keys)
        return "key", " ".join(keys), None
    if op == "scroll":
        b = "4" if a and a[0] == "up" else "5"
        n = _int(a[1], 1, 30) if len(a) > 1 else 3
        _x("xdotool", "click", "--repeat", str(n), "--delay", "40", b)
        return "scroll", a[0] if a else "down", None
    if op == "open":
        url = a[0]
        if not url.startswith(("http://", "https://")) or len(url) > 2000:
            raise ValueError("open takes an http(s) URL")
        _x("xdotool", "key", "ctrl+l")
        _x("xdotool", "type", "--delay", "20", "--", url, timeout=120)
        _x("xdotool", "key", "Return")
        return "open", url[:200], None
    if op == "health":
        return "health", health_line(), None
    raise ValueError("unknown op %r" % op)


# ---------------------------------------------------------------- session

def _worker(ws, jobs):
    while True:
        msg = jobs.get()
        if msg is None:
            return
        rid, op = int(msg.get("id") or 0), str(msg.get("op") or "")
        try:
            if op not in OPS:
                raise ValueError("unknown op %r" % op[:20])
            step, text, jpeg = run_op(op, msg.get("args"))
            if jpeg is not None:
                ws.send(2, b"\x01" + struct.pack(">I", rid) + jpeg)
            else:
                ws.send_json({"id": rid, "ok": True, "step": step, "msg": text})
        except (ConnectionError, OSError) as e:
            if isinstance(e, (ConnectionError, BrokenPipeError, ssl.SSLError)):
                return          # the socket is gone; the session redials
            _reply_err(ws, rid, op, e)
        except Exception as e:  # noqa: BLE001
            _reply_err(ws, rid, op, e)


def _reply_err(ws, rid, op, e):
    try:
        ws.send_json({"id": rid, "ok": False, "step": op,
                      "msg": ("%s: %s" % (type(e).__name__, e))[:400]})
    except Exception:  # noqa: BLE001
        pass


def session(ws, clock=time.monotonic, wall=time.time):
    ws.sock.settimeout(1.0)
    ws.send_json({"hello": 1, "version": VERSION, "screen": screen_size()})
    jobs = queue.Queue()
    t = threading.Thread(target=_worker, args=(ws, jobs), daemon=True)
    t.start()
    last_rx_m, last_rx_w, last_ping = clock(), wall(), 0.0
    try:
        while True:
            now = clock()
            if now - last_ping >= PING_EVERY:
                ws.send_json({"ping": round(wall(), 3)})
                last_ping = now
            if now - last_rx_m > DEAD_AFTER or wall() - last_rx_w > DEAD_AFTER:
                raise ConnectionError("no traffic for %ss" % DEAD_AFTER)
            got = ws.recv()
            if got is None:
                continue
            last_rx_m, last_rx_w = clock(), wall()
            op, payload = got
            if op != 1:
                continue
            try:
                msg = json.loads(payload)
            except ValueError:
                continue
            if isinstance(msg, dict) and "id" in msg and "op" in msg:
                jobs.put(msg)
    finally:
        jobs.put(None)
        ws.close()


def main():
    backoff = 1.0
    while True:
        env = load_env()
        url, token = env.get("NEO_AGENT_URL", ""), env.get("NEO_AGENT_TOKEN", "")
        if not url or not token:
            log("no NEO_AGENT_URL/NEO_AGENT_TOKEN in", ENV_FILE)
            time.sleep(30)
            continue
        try:
            ws = WS(url, token)
            log("connected", urlsplit(url).netloc)
            backoff = 1.0
            session(ws)
        except Exception as e:  # noqa: BLE001
            log("link down:", type(e).__name__, str(e)[:200])
        time.sleep(backoff + random.random())
        backoff = min(backoff * 2, BACKOFF_MAX)


def install_unit():
    os.makedirs(os.path.dirname(UNIT), exist_ok=True)
    with open(UNIT, "w") as f:
        f.write("[Unit]\nDescription=Neo realtime agent\n"
                "After=neo-xvfb.service\n\n[Service]\n"
                "ExecStart=/usr/bin/python3 -u %h/.neo-vm/agent.py\n"
                "Environment=DISPLAY=:1\nRestart=always\nRestartSec=2\n\n"
                "[Install]\nWantedBy=default.target\n")
    for cmd in (["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "neo-agent"],
                ["systemctl", "--user", "restart", "neo-agent"]):
        subprocess.run(cmd, capture_output=True, timeout=30)
    time.sleep(2)
    st = subprocess.run(["systemctl", "--user", "is-active", "neo-agent"],
                        capture_output=True, timeout=10).stdout.decode().strip()
    print("neo-agent %s v%s screen=%s" % (st, VERSION, screen_size()))
    return 0 if st == "active" else 1


def bench(n=5):
    out = {}
    for op in ("shot", "where"):
        ts = []
        for _ in range(n):
            t0 = time.perf_counter()
            run_op(op, [])
            ts.append((time.perf_counter() - t0) * 1000)
        out[op] = {"min_ms": round(min(ts)), "median_ms": round(sorted(ts)[len(ts) // 2])}
    print(json.dumps({"ok": True, "step": "bench", "msg": json.dumps(out),
                      "screen": screen_size()}))
    return 0


if __name__ == "__main__":
    if "--install" in sys.argv:
        sys.exit(install_unit())
    if "--bench" in sys.argv:
        sys.exit(bench())
    main()
