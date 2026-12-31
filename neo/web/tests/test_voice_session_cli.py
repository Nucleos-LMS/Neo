"""tools/voice_session.py — the reader Neo debugs a hands-free session with.

The parts that decide what the debugger SEES: the merged timeline, where
Neo's voice is placed on the right channel (and where it's cut), and how
"unchanged" screen markers resolve to a frame.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "voice_session_cli", _REPO_ROOT / "tools" / "voice_session.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)
vs = cli.vs

T0 = 1_763_553_600_000
KEY = "abcDEF123_key"


def _session(root: Path, sid="hf-20261119-120000Z-abcd") -> Path:
    sd = root / "avery@org7.example" / sid
    (sd / "mic").mkdir(parents=True)
    (sd / "tts").mkdir()
    (sd / "mic" / f"000000-{T0}.webm").write_bytes(b"m0")
    (sd / "mic" / f"000001-{T0 + 10_000}.webm").write_bytes(b"m1")
    (sd / "tts" / f"{vs.clip_id_for_key(KEY)}-{T0 + 1900}.mp3").write_bytes(b"t")
    evs = [
        {"t": T0 + 1900, "type": "tts_play", "tts_key": KEY, "offsetSec": 1.5},
        {"t": T0 + 2000, "type": "tts_started", "tts_key": KEY},
        {"t": T0 + 3000, "type": "barge_window", "max_rms": 0.01},
        {"t": T0 + 5000, "type": "barge_in"},
        {"t": T0 + 6000, "type": "tts_started", "tts_key": "never_copied"},
        {"t": T0 + 50, "type": "session_start"},
    ]
    (sd / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\nnot json\n")
    snaps = [
        {"t": T0 + 100, "reason": "begin", "html": "<p>A</p>", "w": 390, "h": 844},
        {"t": T0 + 5100, "reason": "tick", "same": True},
        {"t": T0 + 9000, "reason": "nav", "html": "<p>B</p>"},
    ]
    (sd / "snapshots.jsonl").write_text("\n".join(json.dumps(s) for s in snaps) + "\n")
    return sd


def test_find_session_by_prefix_and_ambiguity(tmp_path):
    sd = _session(tmp_path)
    assert cli.find_session(tmp_path, "hf-2026") == sd
    _session(tmp_path, "hf-20261119-130000Z-ffff")
    with pytest.raises(SystemExit, match="ambiguous"):
        cli.find_session(tmp_path, "hf-2026")
    with pytest.raises(SystemExit, match="no session"):
        cli.find_session(tmp_path, "zzz")


def test_timeline_is_merged_sorted_and_quiet_by_default(tmp_path):
    data = cli.load(_session(tmp_path))
    assert cli.t0_of(data) == T0
    rows = cli.timeline(data)
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)
    kinds = [r[1] for r in rows]
    assert "barge_window" not in kinds          # 1Hz gate summary hidden
    assert kinds.count("screen") == 2           # "unchanged" marker hidden
    assert kinds.count("mic_file") == 2
    everything = [r[1] for r in cli.timeline(data, everything=True)]
    assert "barge_window" in everything and everything.count("screen") == 3
    only = cli.timeline(data, types={"barge_in"})
    assert [r[1] for r in only] == ["barge_in"]


def test_tts_plan_places_trims_and_seeks(tmp_path):
    data = cli.load(_session(tmp_path))
    plan = cli.tts_plan(data)
    # One clip: the one whose audio the server copied. "never_copied" is skipped.
    assert len(plan) == 1
    c = plan[0]
    assert c["t"] == T0 + 2000                  # when sound came out, not play()
    assert c["offset"] == 1.5                   # resumed mid-paragraph
    assert c["dur"] == pytest.approx(3.0)       # cut at the barge


def test_frames_reuse_last_html_for_unchanged_marker(tmp_path):
    frames = cli.frames_plan(cli.load(_session(tmp_path)))
    assert [f["html"] for f in frames] == ["<p>A</p>", "<p>A</p>", "<p>B</p>"]
    assert "barge_in" in frames[1]["events"]
    assert "barge_window" not in frames[1]["events"]


def test_frame_html_blocks_network_and_escapes_label():
    h = cli.frame_html("<p>x</p>", "body{}", "<script>")
    assert "default-src 'none'" in h
    assert "&lt;script&gt;" in h


def test_stereo_mux_one_side_is_silent_not_infinite(tmp_path):
    l = tmp_path / "l.wav"
    srcs, filt = cli.stereo_mux_args(l, None)
    assert "anullsrc" not in " ".join(srcs) and "c1=0*c0" in filt
    srcs, filt = cli.stereo_mux_args(None, l)
    assert "c0=0*c0|c1=c0" in filt
    with pytest.raises(ValueError):
        cli.stereo_mux_args(None, None)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_audio_mic_left_echo_right(tmp_path):
    sd = _session(tmp_path)
    for p in (sd / "mic").iterdir():
        p.unlink()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=300:d=8",
                    "-c:a", "libopus", str(sd / "mic" / f"000000-{T0}.webm")], check=True)
    tts = next((sd / "tts").iterdir())
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=900:d=8",
                    str(tts)], check=True)
    out = cli.build_audio(sd, cli.load(sd), cli._out_dir(sd, None))
    assert out and out.stat().st_mode & 0o777 == 0o600
    assert (sd / "render").stat().st_mode & 0o777 == 0o700

    def right_rms(at):
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(at), "-t", "0.8", "-i", str(out), "-af",
             "channelsplit=channel_layout=stereo[L][R];[L]anullsink;"
             "[R]astats=metadata=1:reset=0,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
             "-f", "null", "-"], capture_output=True, text=True)
        return r.stdout.strip().splitlines()[-1].split("=")[1]

    assert right_rms(0.5) == "-inf"             # before Neo spoke
    assert right_rms(3.0) != "-inf"             # Neo speaking
    assert right_rms(6.0) == "-inf"             # cut at the barge (5.0s)


def test_audio_summary_flags_hung_plays_heals_and_duplicate_ended(tmp_path):
    sd = _session(tmp_path)
    extra = [
        {"t": T0 + 7000, "type": "tts_started", "tts_key": "slow", "latencyMs": 74000},
        {"t": T0 + 7100, "type": "audio_hb", "tts_key": "wedged", "playPendingMs": 3200},
        {"t": T0 + 7200, "type": "audio_hb", "tts_key": "fine", "playPendingMs": 0},
        {"t": T0 + 7300, "type": "audio_heal", "why": "play_pending", "action": "retry", "attempt": 1},
        {"t": T0 + 7400, "type": "audio_heal", "why": "play_pending", "action": "park_tap", "attempt": 2},
        {"t": T0 + 7500, "type": "tts_ended", "tts_key": "k1", "para": 0},
        {"t": T0 + 7600, "type": "tts_ended", "tts_key": "k1", "para": 0},
        {"t": T0 + 7700, "type": "tts_ended", "tts_key": "k1", "para": 1},
        {"t": T0 + 7800, "type": "audio_stale_event", "ev": "ended"},
    ]
    with (sd / "events.jsonl").open("a") as f:
        f.write("\n".join(json.dumps(e) for e in extra) + "\n")
    data = cli.load(sd)
    h = cli.audio_health(data)
    assert h == {"pending_gt_3s": 2, "heals": {"retry": 1, "park_tap": 1}, "dup_ended": 1, "stale_events": 1}
    line = cli.audio_summary(data)
    assert line.startswith("⚠") and "heals 2" in line and "dup ended 1" in line
    # The 1Hz heartbeat stays out of the default timeline, like barge_window.
    assert "audio_hb" not in [r[1] for r in cli.timeline(data)]


def test_audio_summary_clean_session_says_ok(tmp_path):
    assert cli.audio_summary(cli.load(_session(tmp_path))).startswith("ok")


def test_a_recording_is_not_sent_without_that_persons_permission(tmp_path, monkeypatch):
    from neo.core import ai_consent
    from neo.web import transcribe
    _session(tmp_path)
    sent, asked = [], []

    async def fake(data, mime):
        sent.append(mime)
        return "hello", None
    monkeypatch.setattr(transcribe, "transcribe_audio", fake)
    monkeypatch.setattr(ai_consent, "allows", lambda who, svc, db=None: asked.append((who, svc)) or False)
    with pytest.raises(SystemExit, match="not sent"):
        cli.main(["--root", str(tmp_path), "transcribe", "hf-2026"])
    assert sent == [] and asked == [("avery@org7.example", "deepgram")]
    monkeypatch.setattr(ai_consent, "allows", lambda who, svc, db=None: True)
    assert cli.main(["--root", str(tmp_path), "transcribe", "hf-2026"]) == 0
    assert len(sent) == 2
