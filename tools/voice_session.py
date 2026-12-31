#!/usr/bin/env python3
"""Read back a recorded HANDS-FREE SESSION (Avery: "record every
session, audio and the video of what's happening, so you hear my mic and what
you're saying back, and then debug them - just on my account").

The SPA (web/src/lib/voiceRecorder.ts) records an opted-in account's
hands-free sessions into <root>/<email>/<session-id>/ (layout:
neo/core/voice_sessions.py). This is how Neo — or anyone on the box —
debugs one afterwards:

    voice_session.py list [--email E] [--limit N]
    voice_session.py show <id> [--types barge_trip,route] [--all]
                                    merged timeline (events, screens, audio)
    voice_session.py audio <id>     mic LEFT + Neo's voice RIGHT, one stereo
                                    file aligned to the timeline (ffmpeg)
    voice_session.py render <id>    DOM snapshots -> frames (headless
                                    Chromium), contact.png, session.mp4 (+audio)
    voice_session.py transcribe <id>
                                    mic chunks through the app's own STT
                                    (Deepgram — the same path the live mic
                                    already uses); writes transcript.txt
    voice_session.py optin <email> [--off]
                                    the per-user switch (super-admin action;
                                    same store method as POST
                                    /api/voice-sessions/optin)
    voice_session.py purge [--days 14]

<id> may be a unique prefix. Outputs go INSIDE the session dir (render/),
which is 0700 and purged with it.

PRIVACY: recordings hold the voices of whoever was near the user. Never copy
them into the repo, never send them off this box (transcribe is the one
exception: it uses the STT vendor the live session already streams to, and only
if that person has agreed to it).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import html as _html
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import paths  # noqa: E402
from neo.core import voice_sessions as vs  # noqa: E402

# The 50Hz gate's once-a-second summary: noise in `show` unless asked for.
QUIET_TYPES = {"barge_window", "interim", "audio_hb"}
APP_DIST = Path(os.environ.get("NEO_APP_DIST") or paths.web_root())


# --------------------------------------------------------------------------
# locating sessions
# --------------------------------------------------------------------------

def service_voice_root() -> Path:
    return Path(paths.service_home()) / "voice-sessions"


def default_root() -> Path:
    r = vs.root_dir()
    if r.is_dir():
        return r
    # Run from a shell whose HOME isn't the service user's: the service user
    # stores under its own home.
    alt = service_voice_root()
    return alt if alt.is_dir() else r


def all_sessions(root: Path, email: str | None = None) -> list[Path]:
    out: list[Path] = []
    if not root.is_dir():
        return out
    for udir in sorted(root.iterdir()):
        if not udir.is_dir():
            continue
        if email and udir.name != vs.email_dirname(email):
            continue
        out.extend(sd for sd in udir.iterdir() if sd.is_dir())
    return out


def find_session(root: Path, sid: str) -> Path:
    hits = [sd for sd in all_sessions(root) if sd.name == sid]
    if not hits:
        hits = [sd for sd in all_sessions(root) if sd.name.startswith(sid)]
    if not hits:
        raise SystemExit(f"no session matching {sid!r} under {root}")
    if len(hits) > 1:
        raise SystemExit("ambiguous: " + ", ".join(h.name for h in hits))
    return hits[0]


def read_jsonl(p: Path) -> list[dict]:
    out: list[dict] = []
    if not p.exists():
        return out
    for line in p.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def _t_of_name(name: str) -> int:
    """mic/000003-1763520000000.webm -> 1763520000000 (ms)."""
    stem = name.rsplit(".", 1)[0]
    try:
        return int(stem.rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return 0


def mic_chunks(sd: Path) -> list[tuple[int, Path]]:
    d = sd / "mic"
    if not d.is_dir():
        return []
    return sorted(((_t_of_name(p.name), p) for p in d.iterdir() if p.is_file()),
                  key=lambda x: (x[0], x[1].name))


def tts_files(sd: Path) -> dict[str, Path]:
    """clip id -> file."""
    d = sd / "tts"
    out: dict[str, Path] = {}
    if d.is_dir():
        for p in d.iterdir():
            out[p.name.rsplit("-", 1)[0]] = p
    return out


def load(sd: Path) -> dict:
    meta = {}
    try:
        meta = json.loads((sd / "meta.json").read_text())
    except (OSError, ValueError):
        pass
    events = sorted(read_jsonl(sd / "events.jsonl"), key=lambda e: e.get("t") or 0)
    snaps = sorted(read_jsonl(sd / "snapshots.jsonl"), key=lambda s: s.get("t") or 0)
    return {"meta": meta, "events": events, "snaps": snaps,
            "mic": mic_chunks(sd), "tts": tts_files(sd)}


def t0_of(data: dict) -> int:
    ts = [e["t"] for e in data["events"] if isinstance(e.get("t"), (int, float)) and e["t"] > 0]
    ts += [s["t"] for s in data["snaps"] if isinstance(s.get("t"), (int, float)) and s["t"] > 0]
    ts += [t for t, _ in data["mic"] if t > 0]
    return int(min(ts)) if ts else 0


def fmt_rel(ms: int) -> str:
    sign = "-" if ms < 0 else "+"
    ms = abs(int(ms))
    return f"{sign}{ms // 60000:02d}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def fmt_abs(ms: int) -> str:
    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


# --------------------------------------------------------------------------
# list / show
# --------------------------------------------------------------------------

def cmd_list(args) -> int:
    root = args.root
    rows = []
    for sd in all_sessions(root, args.email):
        data = load(sd)
        t0 = t0_of(data)
        ts = [e.get("t") or 0 for e in data["events"]]
        dur = (max(ts) - t0) if ts and t0 else 0
        trips = sum(1 for e in data["events"] if e.get("type") == "barge_trip")
        errs = sum(1 for e in data["events"] if e.get("type") in (
            "window_error", "unhandled_rejection", "fetch_failed", "card_action_result",
            "play_rejected", "send_failed") and e.get("ok") is not True)
        rows.append((t0, sd, dur, len(data["events"]), len(data["snaps"]),
                     len(data["mic"]), len(data["tts"]), trips, errs, vs.dir_bytes(sd)))
    rows.sort(key=lambda r: r[0], reverse=True)
    if not rows:
        print(f"(no sessions under {root})")
        return 0
    print(f"{'session':40} {'started':24} {'dur':>8} {'events':>6} {'screens':>7} "
          f"{'mic':>4} {'tts':>4} {'barges':>6} {'errors':>6} {'size':>8}  user")
    for t0, sd, dur, ne, ns, nm, nt, trips, errs, size in rows[: args.limit]:
        print(f"{sd.name:40} {fmt_abs(t0) if t0 else '?':24} {dur / 1000:7.0f}s {ne:6} {ns:7} "
              f"{nm:4} {nt:4} {trips:6} {errs:6} {size / 1e6:7.1f}M  {sd.parent.name}")
    return 0


def timeline(data: dict, *, types: set[str] | None = None, everything: bool = False) -> list[tuple[int, str, str]]:
    """(t, kind, text) rows, sorted: events, screens and audio files merged."""
    rows: list[tuple[int, str, str]] = []
    for e in data["events"]:
        typ = str(e.get("type") or "?")
        if types and typ not in types:
            continue
        if not types and not everything and typ in QUIET_TYPES:
            continue
        rest = {k: v for k, v in e.items() if k not in ("t", "type")}
        rows.append((int(e.get("t") or 0), typ, json.dumps(rest, separators=(",", ":"), default=str)))
    if not types or "screen" in types:
        for i, s in enumerate(data["snaps"]):
            if s.get("same") and not everything:
                continue
            label = f"#{i} {s.get('reason', '')} {s.get('w', '?')}x{s.get('h', '?')}"
            if s.get("same"):
                label += " (unchanged)"
            rows.append((int(s.get("t") or 0), "screen", label))
    if not types or "mic" in types:
        for t, p in data["mic"]:
            rows.append((t, "mic_file", f"mic/{p.name} {p.stat().st_size // 1024}KB"))
    rows.sort(key=lambda r: r[0])
    return rows


PLAY_PENDING_FLAG_MS = 3000


def audio_health(data: dict) -> dict:
    """What went wrong with PLAYBACK in a session: plays that hung > 3s
    (tts_started latency or an audio_hb still pending), heals, events dropped
    as stale, and paragraphs whose 'ended' was logged more than once (the
    shared-element bug that read things out of nowhere)."""
    slow_keys: set = set()
    ended: dict = {}
    heals: dict = {}
    stale = 0
    for e in data["events"]:
        ty = e.get("type")
        if ty == "tts_started" and (e.get("latencyMs") or 0) > PLAY_PENDING_FLAG_MS:
            slow_keys.add(e.get("tts_key"))
        elif ty == "audio_hb" and (e.get("playPendingMs") or 0) > PLAY_PENDING_FLAG_MS:
            slow_keys.add(e.get("tts_key"))
        elif ty == "tts_ended":
            k = (e.get("tts_key"), e.get("para"))
            ended[k] = ended.get(k, 0) + 1
        elif ty == "audio_heal":
            a = str(e.get("action") or "?")
            heals[a] = heals.get(a, 0) + 1
        elif ty == "audio_stale_event":
            stale += 1
    return {
        "pending_gt_3s": len(slow_keys),
        "heals": heals,
        "dup_ended": sum(1 for n in ended.values() if n > 1),
        "stale_events": stale,
    }


def audio_summary(data: dict) -> str:
    h = audio_health(data)
    heals = sum(h["heals"].values())
    detail = ",".join(f"{k}={v}" for k, v in sorted(h["heals"].items()))
    parts = [
        f"play pending>3s {h['pending_gt_3s']}",
        f"heals {heals}" + (f" ({detail})" if detail else ""),
        f"dup ended {h['dup_ended']}",
        f"stale events {h['stale_events']}",
    ]
    bad = h["pending_gt_3s"] or heals or h["dup_ended"]
    return ("⚠ " if bad else "ok  ") + " · ".join(parts)


def cmd_show(args) -> int:
    sd = find_session(args.root, args.id)
    data = load(sd)
    t0 = t0_of(data)
    m = data["meta"]
    print(f"session {sd.name}  user {sd.parent.name}")
    print(f"  dir      {sd}")
    if t0:
        print(f"  started  {fmt_abs(t0)}")
    for k in ("user_agent", "platform", "app_version"):
        if m.get(k):
            print(f"  {k:8} {m[k]}")
    print(f"  counts   {m.get('counts', {})}")
    print(f"  audio    {audio_summary(data)}")
    types = set(args.types.split(",")) if args.types else None
    for t, kind, text in timeline(data, types=types, everything=args.all):
        if len(text) > args.width and not args.full:
            text = text[: args.width - 1] + "…"
        print(f"{fmt_rel(t - t0) if t0 else t:>11}  {kind:22} {text}")
    return 0


# --------------------------------------------------------------------------
# audio: mic LEFT, Neo RIGHT
# --------------------------------------------------------------------------

# What ends a clip early: Neo stops reading at a barge, an external pause,
# a new speak, or the session's end.
_TTS_STOPS = {"barge_in", "tts_paused", "speak", "tts_play", "session_end", "tts_ended"}


def tts_plan(data: dict) -> list[dict]:
    """Where each TTS clip actually sounded: [{t, file, offset, dur|None}].

    Placed at its ``tts_started`` (sound really came out), trimmed at the
    first thing that stopped it, and seeked by the paragraph's resume
    offset. A clip the server never copied (expired stash) is skipped."""
    files = data["tts"]
    evs = data["events"]
    plan: list[dict] = []
    for i, e in enumerate(evs):
        if e.get("type") != "tts_started":
            continue
        key = str(e.get("tts_key") or "")
        if not key:
            continue
        f = files.get(vs.clip_id_for_key(key))
        if not f:
            continue
        offset = 0.0
        for p in reversed(evs[:i]):
            if p.get("type") == "tts_play" and p.get("tts_key") == key:
                offset = float(p.get("offsetSec") or 0)
                break
        end = None
        for n in evs[i + 1:]:
            if n.get("type") in _TTS_STOPS:
                end = int(n.get("t") or 0)
                break
        t = int(e.get("t") or 0)
        plan.append({"t": t, "file": f, "offset": offset,
                     "dur": (end - t) / 1000 if end and end > t else None})
    return plan


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _track(inputs: list[tuple[int, Path, float, float | None]], t0: int, out: Path) -> bool:
    """Mix clips placed at absolute ms into one mono wav. Returns False when
    there is nothing to mix."""
    if not inputs:
        return False
    ff = _ffmpeg()
    if not ff:
        raise SystemExit("ffmpeg not found")
    args = [ff, "-hide_banner", "-loglevel", "error", "-y"]
    parts = []
    for i, (t, p, offset, dur) in enumerate(inputs):
        args += ["-i", str(p)]
        trim = f"atrim=start={offset:.3f}" + (f":duration={dur:.3f}" if dur else "")
        delay = max(0, t - t0)
        parts.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=mono,{trim},"
                     f"asetpts=PTS-STARTPTS,adelay={delay}:all=1[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(inputs)))
    parts.append(f"{mix}amix=inputs={len(inputs)}:normalize=0:dropout_transition=0[out]")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write(";\n".join(parts))
        script = fh.name
    try:
        args += ["-filter_complex_script", script, "-map", "[out]", "-ac", "1", str(out)]
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"ffmpeg failed: {r.stderr[-800:]}")
    finally:
        os.unlink(script)
    return True


def _duration(p: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(p)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def stereo_mux_args(left: Path | None, right: Path | None) -> tuple[list[str], str]:
    """ffmpeg inputs + filter for mic LEFT / Neo RIGHT. One side missing ->
    that channel is silent (pan, no infinite generator to hang on); both ->
    each padded to the longer so neither channel is cut short."""
    if left and right:
        d = max(_duration(left), _duration(right))
        pad = f"apad=whole_dur={d:.3f}" if d > 0 else "anull"
        return (["-i", str(left), "-i", str(right)],
                f"[0:a]{pad}[l];[1:a]{pad}[r];[l][r]join=inputs=2:channel_layout=stereo[a]")
    if left:
        return ["-i", str(left)], "[0:a]pan=stereo|c0=c0|c1=0*c0[a]"
    if right:
        return ["-i", str(right)], "[0:a]pan=stereo|c0=0*c0|c1=c0[a]"
    raise ValueError("no audio")


def build_audio(sd: Path, data: dict, out_dir: Path) -> Path | None:
    t0 = t0_of(data)
    mic = [(t, p, 0.0, None) for t, p in data["mic"]]
    tts = [(c["t"], c["file"], c["offset"], c["dur"]) for c in tts_plan(data)]
    if not mic and not tts:
        print("(no audio recorded)")
        return None
    left, right = out_dir / "mic.wav", out_dir / "echo.wav"
    has_l = _track(mic, t0, left)
    has_r = _track(tts, t0, right)
    ff = _ffmpeg()
    out = out_dir / "session-audio.m4a"
    srcs, filt = stereo_mux_args(left if has_l else None, right if has_r else None)
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *srcs,
                        "-filter_complex", filt, "-map", "[a]",
                        "-c:a", "aac", "-b:a", "96k", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg failed: {r.stderr[-800:]}")
    os.chmod(out, 0o600)
    for p in (left, right):
        if p.exists():
            os.chmod(p, 0o600)
    return out


def _out_dir(sd: Path, arg: str | None) -> Path:
    d = Path(arg) if arg else sd / "render"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def cmd_audio(args) -> int:
    sd = find_session(args.root, args.id)
    out = build_audio(sd, load(sd), _out_dir(sd, args.out))
    if out:
        print(f"{out}   (left = mic, right = Neo; t=0 is the session start)")
    return 0


# --------------------------------------------------------------------------
# render: the "video"
# --------------------------------------------------------------------------

def app_css() -> str:
    """The deployed SPA's stylesheet, inlined so a snapshot renders like the
    app did (no network, no JS)."""
    idx = APP_DIST / "index.html"
    try:
        text = idx.read_text()
    except OSError:
        return ""
    import re
    css = ""
    for href in re.findall(r'href="/?(?:app/)?(assets/[^"]+\.css)"', text):
        p = APP_DIST / href
        if p.exists():
            css += p.read_text(errors="replace")
    return css


def frame_html(snap_html: str, css: str, label: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\">"
        f"<style>{css}</style>"
        "<style>#__rec_label{position:fixed;left:0;right:0;bottom:0;z-index:2147483647;"
        "background:rgba(0,0,0,.72);color:#fff;font:12px/1.4 ui-monospace,monospace;padding:3px 6px}"
        "[data-rec-elided]{display:none}</style>"
        f"</head><body>{snap_html}<div id='__rec_label'>{_html.escape(label)}</div></body></html>"
    )


def frames_plan(data: dict) -> list[dict]:
    """Snapshots resolved to full HTML ("unchanged" markers reuse the last
    one), with the events that happened since the previous frame as the
    caption."""
    out: list[dict] = []
    last_html = ""
    evs = [e for e in data["events"] if e.get("type") not in QUIET_TYPES]
    j = 0
    for s in data["snaps"]:
        html = s.get("html") or ""
        if s.get("same") or not html:
            html = last_html
        if not html:
            continue
        last_html = html
        t = int(s.get("t") or 0)
        since = []
        while j < len(evs) and int(evs[j].get("t") or 0) <= t:
            since.append(str(evs[j].get("type")))
            j += 1
        out.append({"t": t, "html": html, "w": int(s.get("w") or 390), "h": int(s.get("h") or 844),
                    "reason": s.get("reason", ""), "events": since[-6:]})
    return out


def cmd_render(args) -> int:
    sd = find_session(args.root, args.id)
    data = load(sd)
    out_dir = _out_dir(sd, args.out)
    frames = frames_plan(data)
    if not frames:
        print("(no snapshots recorded)")
        return 1
    if len(frames) > args.max_frames:
        step = len(frames) / args.max_frames
        frames = [frames[int(i * step)] for i in range(args.max_frames)]
    t0 = t0_of(data)
    css = "" if args.no_css else app_css()
    fdir = out_dir / "frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir()
    os.chmod(fdir, 0o700)
    from playwright.sync_api import sync_playwright

    paths: list[Path] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(java_script_enabled=False, offline=True)
        page = ctx.new_page()
        for i, f in enumerate(frames):
            w = max(320, min(f["w"], 1600))
            h = max(480, min(f["h"], 1400))
            page.set_viewport_size({"width": w, "height": h})
            label = f"{fmt_rel(f['t'] - t0)}  {f['reason']}  {' '.join(f['events'])}"
            page.set_content(frame_html(f["html"], css, label), wait_until="domcontentloaded")
            p = fdir / f"{i:06d}.png"
            page.screenshot(path=str(p))
            paths.append(p)
        # Contact sheet: up to --sheet frames, evenly picked, captioned.
        n = min(args.sheet, len(paths))
        pick = [int(k * len(paths) / n) for k in range(n)] if n else []
        cells = "".join(
            f"<figure><img src='data:image/png;base64,{_b64(paths[k])}'>"
            f"<figcaption>{_html.escape(fmt_rel(frames[k]['t'] - t0))} {_html.escape(frames[k]['reason'])}"
            f"<br>{_html.escape(' '.join(frames[k]['events']))}</figcaption></figure>"
            for k in pick)
        page.set_viewport_size({"width": 1600, "height": 900})
        page.set_content(
            "<!doctype html><style>body{margin:8px;font:11px ui-monospace,monospace;background:#111;color:#ddd}"
            "main{display:grid;grid-template-columns:repeat(6,1fr);gap:6px}figure{margin:0}"
            "img{width:100%;border:1px solid #333}</style>"
            f"<h3>{_html.escape(sd.name)} — {_html.escape(fmt_abs(t0) if t0 else '')}</h3><main>{cells}</main>")
        sheet = out_dir / "contact.png"
        page.screenshot(path=str(sheet), full_page=True)
        browser.close()
    for p in [*paths, sheet]:
        os.chmod(p, 0o600)
    print(f"{len(paths)} frames -> {fdir}")
    print(f"contact sheet -> {sheet}")

    ff = _ffmpeg()
    if not ff:
        print("(ffmpeg not found: no mp4)")
        return 0
    # Real-time video: each frame holds until the next snapshot.
    lst = out_dir / "frames.txt"
    with lst.open("w") as fh:
        for k, p in enumerate(paths):
            nxt = frames[k + 1]["t"] if k + 1 < len(frames) else frames[k]["t"] + 2000
            start = t0 if k == 0 else frames[k]["t"]
            fh.write(f"file '{p}'\nduration {max(0.04, (nxt - start) / 1000):.3f}\n")
        fh.write(f"file '{paths[-1]}'\n")
    audio = None if args.no_audio else build_audio(sd, data, out_dir)
    mp4 = out_dir / "session.mp4"
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if audio:
        cmd += ["-i", str(audio), "-c:a", "copy"]
    cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "-r", "10",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", str(mp4)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    lst.unlink(missing_ok=True)
    if r.returncode != 0:
        print(f"ffmpeg failed: {r.stderr[-800:]}")
        return 1
    os.chmod(mp4, 0o600)
    print(f"video -> {mp4}" + ("  (with audio: left = mic, right = Neo)" if audio else ""))
    return 0


def _b64(p: Path) -> str:
    import base64
    return base64.b64encode(p.read_bytes()).decode()


# --------------------------------------------------------------------------
# transcribe
# --------------------------------------------------------------------------

def cmd_transcribe(args) -> int:
    sd = find_session(args.root, args.id)
    data = load(sd)
    t0 = t0_of(data)
    # The folder is named after the person whose voice it is.
    from neo.core import ai_consent
    if not ai_consent.allows(sd.parent.name, ai_consent.HEARING):
        raise SystemExit("not sent: this person has not agreed to "
                         f"{ai_consent.name(ai_consent.HEARING)} in Settings > General > AI companies")
    from neo.web.transcribe import transcribe_audio

    lines = []

    async def run():
        for t, p in data["mic"]:
            mime = {"webm": "audio/webm", "m4a": "audio/mp4", "ogg": "audio/ogg",
                    "mp3": "audio/mpeg", "wav": "audio/wav"}.get(p.suffix.lstrip("."), "application/octet-stream")
            text, err = await transcribe_audio(p.read_bytes(), mime)
            row = f"{fmt_rel(t - t0)}  {p.name:28} {text if not err else '[' + err + ']'}"
            lines.append(row)
            print(row, flush=True)

    asyncio.run(run())
    out = _out_dir(sd, args.out) / "transcript.txt"
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"-> {out}")
    return 0


# --------------------------------------------------------------------------
# optin / purge
# --------------------------------------------------------------------------

def cmd_optin(args) -> int:
    from neo.core.storage import Store
    import time as _time

    db = Path(args.db or os.environ.get("NEO_STATE_DB") or paths.state_db_path())
    if not db.exists():
        raise SystemExit(f"state db not found: {db} (pass --db)")
    store = Store.system(db, reason="voice_session optin (super-admin tool)")
    on = not args.off
    store.set_voice_debug_recording(args.email.strip().lower(), on, now=int(_time.time()))
    got = bool((store.get_user_settings(args.email.strip().lower()) or {}).get("voice_debug_recording"))
    print(f"voice_debug_recording for {args.email.strip().lower()} = {got}  ({db})")
    return 0 if got == on else 1


def cmd_pull(args) -> int:
    """Copy sessions out of the SERVICE's store into a local root this user can
    read. The web service's store is private to it (0700); this tool runs as
    the service user from a turn. So it asks the service over loopback, as the turn's requester
    (X-Neo-Turn-Token) — own sessions, or anyone's for a super admin."""
    import io
    import json as _json
    import tarfile
    import urllib.parse
    import urllib.request

    tok = (os.environ.get("NEO_TURN_TOKEN") or "").strip()
    if not tok:
        raise SystemExit("NEO_TURN_TOKEN is not set (run inside a turn)")
    base = f"http://127.0.0.1:{os.environ.get('VULCAN_PORT') or '8443'}/api/voice-sessions"
    q = f"?email={urllib.parse.quote(args.email)}" if args.email else ""

    def get(path: str) -> bytes:
        req = urllib.request.Request(base + path, headers={"X-Neo-Turn-Token": tok})
        with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 — loopback
            return r.read()

    listing = _json.loads(get("/list" + q))
    email = listing.get("email") or args.email
    sessions = listing.get("sessions") or []
    want = set(args.ids or [])
    root = Path(args.root or service_voice_root())
    dest_user = root / vs.email_dirname(email)
    n = 0
    for s_ in sessions:
        sid = s_.get("id") or ""
        if want and sid not in want:
            continue
        if not vs.SESSION_ID_RE.match(sid):
            continue
        data = get(f"/{sid}/export" + q)
        sd = dest_user / sid
        sd.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700) if root.exists() else None
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():
                # Regular files with plain relative names only.
                if not m.isfile() or m.name.startswith("/") or ".." in Path(m.name).parts:
                    continue
                out = sd / m.name
                out.parent.mkdir(parents=True, exist_ok=True)
                fh = tar.extractfile(m)
                if fh is None:
                    continue
                fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as w:
                    w.write(fh.read())
                # Its own time, so the copy expires with the recording.
                os.utime(out, (m.mtime, m.mtime))
        n += 1
        print(f"pulled {sid}  ({s_.get('bytes', 0)} bytes) -> {sd}")
    print(f"{n} session(s) pulled into {root}")
    return 0


def cmd_purge(args) -> int:
    removed = vs.purge_expired(args.root, days=args.days)
    for r in removed:
        print(f"removed {r}")
    print(f"{len(removed)} session(s) older than {args.days} days removed")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=None, help="sessions root (default: the app's)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list")
    p.add_argument("--email")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("show")
    p.add_argument("id")
    p.add_argument("--types", help="comma list of event types (plus 'screen', 'mic')")
    p.add_argument("--all", action="store_true", help="include barge_window / interim / audio_hb / unchanged screens")
    p.add_argument("--full", action="store_true", help="don't truncate long lines")
    p.add_argument("--width", type=int, default=220)
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("audio")
    p.add_argument("id")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_audio)

    p = sub.add_parser("render")
    p.add_argument("id")
    p.add_argument("--out")
    p.add_argument("--max-frames", type=int, default=1500)
    p.add_argument("--sheet", type=int, default=36)
    p.add_argument("--no-css", action="store_true")
    p.add_argument("--no-audio", action="store_true")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("transcribe")
    p.add_argument("id")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_transcribe)

    p = sub.add_parser("optin")
    p.add_argument("email")
    p.add_argument("--off", action="store_true")
    p.add_argument("--db")
    p.set_defaults(fn=cmd_optin)

    p = sub.add_parser("pull", help="copy sessions from the service (loopback, turn token)")
    p.add_argument("ids", nargs="*")
    p.add_argument("--email")
    p.set_defaults(fn=cmd_pull)

    p = sub.add_parser("purge")
    p.add_argument("--days", type=int, default=vs.RETENTION_DAYS)
    p.set_defaults(fn=cmd_purge)

    args = ap.parse_args(argv)
    args.root = args.root or default_root()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
