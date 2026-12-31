// The menu-bar glyph: the Neo mark, encoded as a real PNG.
//
// THREE failures live in this file, and all three are why it looks the way
// it does.
//
// 1. It used to be an SVG data URL, which looks like it works and does not:
//    Electron's nativeImage decodes PNG and JPEG only, so an SVG data URL
//    yields an EMPTY 0x0 image, and `new Tray(empty)` puts an invisible item
//    in the menu bar. The app was running and unreachable — no Settings, no
//    Check for updates, nothing to click (shipped so since 0.4.0).
//
// 2. The fix for (1) drew a plain coloured DOT. It was clickable, but it was
//    an anonymous grey circle among the other menu-bar icons — nothing said
//    "Neo" (Avery: "the lack of a toolbar echo icon").
//
// 3. The fix for (2) rebuilt the robot from primitives (antenna, flat head,
//    sleepy eye arcs, round body) in code. That is a "weird approximation",
//    not the robot we designed. So the glyph is
//    now the DESIGNED robot (web/public/echo-icon.png): its silhouette
//    was traced from that art into a 22pt menu-bar template (approved by
//    Avery) and is embedded below as 8-bit alpha masks
//    at 22px and 44px. Never redraw it from shapes.
//
// We still ship NO binary asset file: the masks live in this module and a
// minimal PNG writer (zlib is in Node) tints them with the status colour, so
// the glyph stays a pure function of that colour, the three bridge states
// stay one code path, and there is no asset to lose in packaging.

const zlib = require('zlib');

function crc32(buf) {
  let c = ~0;
  for (let i = 0; i < buf.length; i++) {
    c ^= buf[i];
    for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
  }
  return ~c >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body), 0);
  return Buffer.concat([len, body, crc]);
}

/** Encode raw RGBA pixels (width*height*4) as a PNG buffer. */
function encodePng(rgba, width, height) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // colour type: RGBA
  // 10..12 = compression/filter/interlace, all 0
  const stride = width * 4;
  const raw = Buffer.alloc((stride + 1) * height);
  for (let y = 0; y < height; y++) {
    raw[y * (stride + 1)] = 0; // filter: none
    rgba.copy(raw, y * (stride + 1) + 1, y * stride, (y + 1) * stride);
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

function parseHex(hex) {
  const h = hex.replace('#', '');
  return [
    parseInt(h.slice(0, 2), 16),
    parseInt(h.slice(2, 4), 16),
    parseInt(h.slice(4, 6), 16),
  ];
}

// ---------------------------------------------------------------------------
// The designed robot's silhouette: SIZE*SIZE alpha bytes, row-major, traced
// from web/public/echo-icon.png. The padding is part of the
// mask, so it fills a square canvas as-is.
// ---------------------------------------------------------------------------

const MASK_B64 = {
  22:
  'AAAAAAAAAABYNwAAAAAAAAAAAAAAAAAAAAAAAAAp/+EAAAAAAAAAAAAAAAAAAAAAAAAABaGbAAEl' +
  'PyMAAAAAAAAAAAAAAAAAAAAy1qvq////3WEBAAAAAAAAAAAAL53l///ws3NXeNb/nQEAAAAAAAAA' +
  'cvz5uHg2AyVUPgMFmf9sAAAAAAAAXf+7GxJen+L////SHAPP6QUAAAAACOnUCU3x//////TG+cEA' +
  'Zv88AAAAAEv/Wxjz//////QmKzL8ICv/bgAAAAB2/yRk/3UFTfvKKv+A90Aj/3gAAAAAcP8pbO0K' +
  '7TfL+rr///0cVv9QAAAAAED/YS/9nf/5//////+WBs3vCwAAAAAH7scBmv///////9t5F7T/aQAA' +
  'AAAAAHv/iwNqxNajYUhoq/P/hAAAAAAAAAAEsf/JaEdlo+T//+qm52MAAAAAAAAAAAR67P////Cx' +
  '7joCAIuvAAAAAAAAAAAAAAVl8zADJOzpOABwyQAAAAAAAAAAAAAAKP8WAHn//5MAlKsAAAAAAAAA' +
  'AAAAAADUiQAr6/NAHvBWAAAAAAAAAAAAAAAAQPmACQYHO9q2AQAAAAAAAAAAAAAAAABJ5fPP4v2c' +
  'CgAAAAAAAAAAAAAAAAAAAAhNcGIeAAAAAAAAAA==',
  44:
  'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' +
  'AAAAguK8HwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAEf///+wAAAAAAAA' +
  'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAZf///8kAAAAAAAAAAAAAAAAAAAAAAAAA' +
  'AAAAAAAAAAAAAAAAAAAAAAAAAAAT4f/+YAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' +
  'AAAAAAAAAAAPkf0TAAAABjhjeXdfMQIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAr/1g0' +
  'd7fz////////6YwcAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABMHD8/v////////////////Z3' +
  'AgAAAAAAAAAAAAAAAAAAAAAAAAAAABdoq+r///////////nLr7HQ/P////+zCgAAAAAAAAAAAAAA' +
  'AAAAAAAAAByf+f/////////7x4ZECgAAAAATc+n///+4BAAAAAAAAAAAAAAAAAAAAABZ8f//////' +
  '/c6LTA0AAAAAAAAAAAAAE7b///+FAAAAAAAAAAAAAAAAAAAAeP7////mlVESAAAAAAApbKCvm2AM' +
  'AAAAA7D///ssAAAAAAAAAAAAAAAAAF3////wawYAAAAAIGGj5v///////+tdAAAADd///6gAAAAA' +
  'AAAAAAAAAAAh9P//2yYAAAFHmdv///////////////92AAAAWv//+RIAAAAAAAAAAAAAAKf//+4k' +
  'AAAixf////////////////////4/AAAF7f//VwAAAAAAAAAAAAAh/f//YwAAJ+r/////////////' +
  '//K3vfn//8YAAACn//+XAAAAAAAAAAAAAHb//98DAATP//////////////++EwAAI9v//x8AAGn/' +
  '/8wAAAAAAAAAAAAAtf//iAAAW///////////////9hUPi30DN///XgAARP//6gAAAAAAAAAAAADe' +
  '//9QAACx////pT0tdfL///+9AIj//2oV//+EAAA5///vAAAAAAAAAAAAAO///zcAAN///5UADB0A' +
  'P/3//8gAf////ff//4IAAE7//+QAAAAAAAAAAAAA7P//PgAA6v//GB3q/mIAwP///XnH////////' +
  'XAAAgf//vgAAAAAAAAAAAADS//9jAADN//sAUv//0BrF//////////////gUAAHW//+CAAAAAAAA' +
  'AAAAAKL//58AAI///1+L////////////////////jQAAVP///y0AAAAAAAAAAAAAYv//4wIAL/7/' +
  '/////////////////////8cJABfl//+8AAAAAAAAAAAAAAAd/v//SgAAm///////////////////' +
  '//+oDgAW0v//+zEAAAAAAAAAAAAAAAC+///RBQAKvf///////////////9mUOQAATeP///92AAAA' +
  'AAAAAAAAAAAAAEX///+VAAAIjfv////////joGAcAAM0d83/////kwAAAAAAAAAAAAAAAAAAAKn/' +
  '//+XBwAAHHOlr59oJwABLXCv7////////4AAAAAAAAAAAAAAAAAAAAAAEdj////VUwQAAAAAACho' +
  'qur//////////v7/jgAAAAAAAAAAAAAAAAAAAAAAHNf/////67CRkKzk///////////1uXYkof/x' +
  'CQAAAAAAAAAAAAAAAAAAAAAAEKb///////////////////qAPAYAAAA4//9KAAAAAAAAAAAAAAAA' +
  'AAAAAAAAAD+3/f////////vHg0TA/ysAAAAAAALz/3wAAAAAAAAAAAAAAAAAAAAAAAAAAAAWV7v/' +
  '8XhIDAAABrT/+60VAAAAANb/jwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgP/iAAAAAACL/////8IA' +
  'AAAA2/+OAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABo//sKAAAAAO3//////yMAAAr6/3IAAAAAAAAA' +
  'AAAAAAAAAAAAAAAAAAAAADP//08AAAAA8///////KAAAUf//OwAAAAAAAAAAAAAAAAAAAAAAAAAA' +
  'AAAAAt//wQAAAACd/////9MCAAHI/+ICAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAcP//agAAAA+x' +
  '///QJAAAdf//cAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAG0v/8XwAAAAAYIgAAAG78/9AGAAAA' +
  'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAo7P//pCYAAAAAADi1///qIwAAAAAAAAAAAAAAAAAAAAAA' +
  'AAAAAAAAAAAAAAAv4v///s+hkq3j////2ykAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAT' +
  'm/v/////////9osMAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAH3u52+rYrWgSAAAA' +
  'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==',
};

const MASKS = {};
function mask(n) {
  if (!MASKS[n]) {
    const buf = Buffer.from(MASK_B64[n], 'base64');
    if (buf.length !== n * n) throw new Error('tray mask ' + n + ' is corrupt');
    MASKS[n] = buf;
  }
  return MASKS[n];
}

/**
 * The robot's alpha at `size`x`size`. 22 and 44 are the traced masks
 * verbatim; any other size is an exact area-average of the 44px mask (a box
 * filter with fractional coverage), so a 32px@2x glyph is still the traced
 * shape, just resampled.
 */
function alphaAt(size) {
  if (size === 22 || size === 44) return mask(size);
  const src = mask(44);
  const S = 44;
  const k = S / size;
  const out = Buffer.alloc(size * size);
  for (let y = 0; y < size; y++) {
    const y0 = y * k;
    const y1 = y0 + k;
    for (let x = 0; x < size; x++) {
      const x0 = x * k;
      const x1 = x0 + k;
      let sum = 0;
      for (let sy = Math.floor(y0); sy < Math.min(S, Math.ceil(y1)); sy++) {
        const wy = Math.min(y1, sy + 1) - Math.max(y0, sy);
        for (let sx = Math.floor(x0); sx < Math.min(S, Math.ceil(x1)); sx++) {
          const wx = Math.min(x1, sx + 1) - Math.max(x0, sx);
          sum += src[sy * S + sx] * wx * wy;
        }
      }
      out[y * size + x] = Math.max(0, Math.min(255, Math.round(sum / (k * k))));
    }
  }
  return out;
}

/**
 * The designed Neo robot in `color`, `size`x`size`. Returns PNG bytes.
 */
function echoPng(color, size) {
  const [r, g, b] = parseHex(color);
  const a = alphaAt(size);
  const px = Buffer.alloc(size * size * 4);
  for (let i = 0; i < size * size; i++) {
    px[i * 4] = r;
    px[i * 4 + 1] = g;
    px[i * 4 + 2] = b;
    px[i * 4 + 3] = a[i];
  }
  return encodePng(px, size, size);
}

module.exports = { echoPng, encodePng };
