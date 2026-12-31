"""The menu-bar item must have an icon, and it must be the ECHO icon.

Two real failures are pinned here.

1. Alex could not find Settings or "Check for updates" on his
   Mac, twice, and was right — the tray glyph was built with
   `nativeImage.createFromDataURL('data:image/svg+xml;...')`, and Electron's
   nativeImage decodes PNG/JPEG ONLY. An SVG data URL returns an EMPTY 0x0
   image, `new Tray(empty)` draws nothing, and the entire menu (Settings,
   Check for updates, Start/Stop bridge, Quit) was unreachable from 0.4.0 on.
   The app looked healthy from the server the whole time: it was pairing,
   heartbeating and reporting status, just with no way for its owner to
   touch it.

2. The fix for (1) drew a plain coloured DOT. Clickable, but an
   anonymous circle with nothing about it saying "Neo" ("can we fix the
   lack of a toolbar echo icon"). So the glyph must be the Neo MARK, and a
   bare disc has to fail these tests.

Nothing about either is visible to a python test that only reads code, so
these drive the REAL desktop/tray_icon.js under node, decode the PNG it
produces, and look at the pixels.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TRAY_JS = REPO / "desktop" / "tray_icon.js"
MAIN_JS = REPO / "desktop" / "main.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not TRAY_JS.exists(),
    reason="node (or desktop/tray_icon.js) not available",
)

# A PNG decoder for exactly the PNGs tray_icon.js writes (8-bit RGBA, filter
# 0 on every row), so the assertions below can talk about pixels.
DECODE = r"""
const zlib = require('zlib');
function decode(buf) {
  const width = buf.readUInt32BE(16), height = buf.readUInt32BE(20);
  let off = 8, idat = [];
  while (off < buf.length) {
    const len = buf.readUInt32BE(off);
    const type = buf.toString('ascii', off + 4, off + 8);
    if (type === 'IDAT') idat.push(buf.slice(off + 8, off + 8 + len));
    off += 12 + len;
  }
  const raw = zlib.inflateSync(Buffer.concat(idat));
  const stride = width * 4, px = [];
  for (let y = 0; y < height; y++) {
    const filter = raw[y * (stride + 1)];
    if (filter !== 0) throw new Error('unexpected PNG filter ' + filter);
    const row = [];
    for (let x = 0; x < width; x++) {
      const i = y * (stride + 1) + 1 + x * 4;
      row.push([raw[i], raw[i + 1], raw[i + 2], raw[i + 3]]);
    }
    px.push(row);
  }
  return { width, height, px };
}
"""

PROBE = DECODE + r"""
const tray = require(process.env.TRAY_JS);
const out = {};
for (const [name, color] of [['off', '#6b7280'], ['idle', '#22c55e'], ['inuse', '#3b82f6']]) {
  const b = tray.echoPng(color, 32);
  const img = decode(b);
  const alpha = img.px.map(r => r.map(p => p[3]));
  out[name] = {
    bytes: b.length,
    magic: Array.from(b.slice(0, 8)),
    width: b.readUInt32BE(16),
    height: b.readUInt32BE(20),
    bitDepth: b[24],
    colorType: b[25],
    alpha,
  };
}
console.log(JSON.stringify(out));
"""

PNG_MAGIC = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]
SOLID = 200  # alpha at/above this counts as "inked"


def _probe() -> dict:
    res = subprocess.run(
        ["node", "-e", PROBE],
        capture_output=True,
        text=True,
        timeout=60,
        env={"TRAY_JS": str(TRAY_JS), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_tray_glyph_is_a_real_png_in_every_state() -> None:
    out = _probe()
    assert set(out) == {"off", "idle", "inuse"}
    for state, info in out.items():
        assert info["magic"] == PNG_MAGIC, f"{state} is not a PNG"
        assert (info["width"], info["height"]) == (32, 32), state
        assert info["bitDepth"] == 8 and info["colorType"] == 6, state
        assert info["bytes"] > 100, f"{state} encoded to suspiciously few bytes"


def test_the_glyph_is_inked_and_centred() -> None:
    # A blank or near-blank image is the invisible-tray failure in
    # another costume, so demand a real amount of ink in the middle.
    alpha = _probe()["idle"]["alpha"]
    inked = sum(1 for row in alpha for a in row if a >= SOLID)
    assert 150 < inked < 700, f"32x32 glyph has {inked} solid px — blank or a solid block"
    mid = [a for row in alpha[12:20] for a in row[12:20]]
    assert sum(1 for a in mid if a >= SOLID) > 40, "nothing drawn in the middle"


def test_the_glyph_is_the_echo_mark_not_a_dot() -> None:
    # The Neo mark's two giveaways, both of which a plain disc fails:
    #   * an ANTENNA — a thin stalk near the top, with clear air either side;
    #   * KNOCKED-OUT EYES — transparent pixels enclosed by inked ones.
    alpha = _probe()["idle"]["alpha"]
    w = len(alpha[0])

    antenna_rows = [y for y in range(0, 6) if any(a >= SOLID for a in alpha[y])]
    assert antenna_rows, "no antenna: nothing drawn in the top rows"
    for y in antenna_rows:
        row = alpha[y]
        lit = [x for x, a in enumerate(row) if a >= SOLID]
        assert max(lit) - min(lit) <= w // 3, (
            f"row {y} is {max(lit) - min(lit) + 1}px wide — that is a head/disc, "
            "not an antenna stalk"
        )
        assert all(a < SOLID for a in row[: w // 4]), f"row {y} inked at the left edge"
        assert all(a < SOLID for a in row[-(w // 4) :]), f"row {y} inked at the right edge"

    holes = 0
    for row in alpha:
        lit = [x for x, a in enumerate(row) if a >= SOLID]
        if len(lit) < 2:
            continue
        holes += sum(1 for x in range(min(lit), max(lit)) if row[x] < SOLID // 2)
    assert holes >= 8, (
        f"only {holes} enclosed transparent px — the eyes/button are not knocked "
        "out, so this is a filled blob rather than the Echo mark"
    )


def test_the_three_states_are_visually_distinct() -> None:
    # grey/green/blue carry the bridge's status; identical bytes would mean
    # the colour argument stopped being honoured.
    res = subprocess.run(
        [
            "node",
            "-e",
            "const t=require(process.env.TRAY_JS);"
            "const a=t.echoPng('#6b7280',32).toString('base64');"
            "const b=t.echoPng('#22c55e',32).toString('base64');"
            "const c=t.echoPng('#3b82f6',32).toString('base64');"
            "console.log(JSON.stringify([a===b, b===c, a===c]));",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env={"TRAY_JS": str(TRAY_JS), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout.strip()) == [False, False, False]


def test_the_tray_never_goes_back_to_an_svg_data_url() -> None:
    # This is the exact line that shipped an invisible menu bar item.
    src = MAIN_JS.read_text()
    assert "image/svg+xml" not in src, (
        "nativeImage cannot decode SVG — an SVG data URL yields an empty "
        "image and the tray renders with no icon"
    )
    assert "trayIcon.echoPng" in src, "the tray glyph must come from tray_icon.js"


def test_the_idle_glyph_is_a_template_image() -> None:
    # A fixed grey washes out on a light menu bar; template mode lets macOS
    # draw the idle glyph in the menu bar's own foreground colour. The active
    # states must NOT be templates — their colour is the status.
    src = MAIN_JS.read_text()
    assert "setTemplateImage(false)" not in src, (
        "the idle glyph must be a template image so macOS can adapt it to a "
        "light or dark menu bar"
    )
    assert "setTemplateImage(" in src, "the tray glyph must set template mode explicitly"


def test_the_glyph_is_the_designed_robot_not_the_flat_redraw() -> None:
    # The glyph used to be the robot REBUILT from
    # primitives (flat head, sleepy eye arcs, round body), which is
    # mirror-symmetric about its antenna. The designed robot is tilted, so its
    # silhouette is clearly asymmetric. A symmetric glyph means somebody drew
    # the approximation again. Also pin the shipped 22/44 sizes as real glyphs.
    probe = DECODE + r"""
const tray = require(process.env.TRAY_JS);
const out = {};
for (const n of [22, 32, 44]) {
  const img = decode(tray.echoPng('#22c55e', n));
  out[n] = img.px.map(r => r.map(p => p[3]));
}
console.log(JSON.stringify(out));
"""
    res = subprocess.run(["node", "-e", probe], capture_output=True, text=True,
                         timeout=60, env={"TRAY_JS": str(TRAY_JS), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    for n, alpha in out.items():
        n = int(n)
        assert len(alpha) == n and len(alpha[0]) == n, n
        total = sum(sum(row) for row in alpha)
        assert total > 0, f"{n}px glyph is blank"
        # Best mirror match over horizontal shifts, so an off-centre symmetric
        # mark cannot sneak through by translation.
        best = min(
            sum(abs(alpha[y][x] - (alpha[y][c - x] if 0 <= c - x < n else 0))
                for y in range(n) for x in range(n))
            for c in range(n // 2, 3 * n // 2)
        )
        assert best / total > 0.35, (
            f"{n}px glyph is mirror-symmetric (asymmetry {best / total:.2f}) — "
            "that is the flat redraw, not the tilted designed robot"
        )
