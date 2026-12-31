"""Generate PhoenixMark geometry -> web/src/components/phoenixGeometry.ts

  python3 web/scripts/phoenix_geometry.py web/src/components/phoenixGeometry.ts

Design space is free-form; every shape is kept as a POLYGON (list of points)
until the end, then the whole bird is fitted into the 128-unit viewBox
(uniform scale + translate), mirrored for the right wing, and smoothed into a
Catmull-Rom cubic path. Anchors (gradient centers, wing pivots) are fitted
with the same transform and emitted alongside, so the TSX never hardcodes a
coordinate that the fit could move.

Shapes are 'ribbons': a centerline (one or more cubic beziers) offset by a
width profile w(t).
"""
import json
import math
import sys

PAD = 2.5  # viewBox margin (units of 128)


def bez(p0, p1, p2, p3, t):
    u = 1 - t
    return (u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
            u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1])


def sample(segs, n):
    """segs: list of 4-point cubics, chained. n samples over the whole run."""
    pts = []
    k = len(segs)
    for i in range(n + 1):
        g = i / n * k
        s = min(int(g), k - 1)
        pts.append(bez(*segs[s], g - s))
    return pts


def ribbon(segs, wfn, n=18):
    if isinstance(segs[0][0], (int, float)):
        segs = [segs]
    c = sample(segs, n)
    left, right = [], []
    for i, (x, y) in enumerate(c):
        a = c[max(0, i - 1)]
        b = c[min(len(c) - 1, i + 1)]
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy) or 1
        nx, ny = -dy / L, dx / L
        w = wfn(i / n)
        left.append((x + nx * w, y + ny * w))
        right.append((x - nx * w, y - ny * w))
    return left + right[::-1]


def ellipse(cx, cy, rx, ry, rot=0, n=14):
    r = math.radians(rot)
    out = []
    for i in range(n):
        a = 2 * math.pi * i / n
        x, y = rx * math.cos(a), ry * math.sin(a)
        out.append((cx + x * math.cos(r) - y * math.sin(r), cy + x * math.sin(r) + y * math.cos(r)))
    return out


def polar(o, ang, r):
    a = math.radians(ang)
    return (o[0] + math.cos(a) * r, o[1] + math.sin(a) * r)


def feather(base, ang, length, width, bend, *, tongues=3, shaft=True):
    """A broad blade from base along ang, the tip curling by `bend` degrees,
    breaking into flame tongues. -> dict(blade, flames[], shaft)."""
    tip = polar(base, ang + bend, length)
    c1 = polar(base, ang, length * 0.4)
    c2 = polar(tip, ang + bend * 1.7 + 180, length * 0.36)
    seg = (base, c1, c2, tip)
    blade = ribbon(seg, lambda t: width * (0.45 + 0.55 * math.sin(math.pi * min(1, 0.25 + t))) *
                   (1 - max(0, (t - 0.72) / 0.28) ** 1.6) + 0.2, 10)
    flames = []
    spec = {3: ((-20, .30, .5), (2, .44, .66), (24, .28, .46)),
            2: ((-14, .32, .55), (16, .36, .55)),
            0: ()}[tongues]
    for k, (da, lf, wf) in enumerate(spec):
        b = bez(*seg, 0.7)
        a0 = ang + bend * 1.25 + da
        t_tip = polar(b, a0, length * lf)
        t_c1 = polar(b, a0 - 10, length * lf * 0.4)
        t_c2 = polar(t_tip, a0 + 180 + (26 if k % 2 == 0 else -22), length * lf * 0.5)
        flames.append(ribbon((b, t_c1, t_c2, t_tip),
                             lambda t, w=width * wf: w * (1 - t) ** 1.15 + 0.04, 6))
    sh = None
    if shaft:
        sh = ribbon((base, c1, c2, bez(*seg, 0.86)), lambda t: 0.42 * (1 - t) + 0.08, 6)
    return blade, flames, sh


# --------------------------------------------------------------------------- #
# The bird (design space; fitted later)                                        #
# --------------------------------------------------------------------------- #

SHOULDER = (57, 57)
TAIL_ROOT = (64, 86)


def wing_left():
    W = {"secondaries": [], "secondaryFlames": [], "primaries": [], "primaryFlames": [],
         "shafts": [], "coverts": [], "covertRow": []}
    # Secondaries hang off the arm, sweeping out and down; back layer.
    arm = [(56, 60), (50, 55), (44, 50), (38, 45), (33, 40)]
    for i, b in enumerate(arm):
        bl, fl, sh = feather(b, 148 - i * 7, 21 + i * 2.2, 4.0, 16, tongues=2 if i >= 1 else 0)
        W["secondaries"].append(bl)
        W["secondaryFlames"] += fl
    # Primaries fan from the hand, raised high; each tip breaks into flame.
    hand = [(33, 41), (31, 37), (30, 33), (30.5, 29.5), (32, 26)]
    angs = [-184, -164, -144, -124, -104]
    lens = [34, 41, 45, 43, 36]
    for b, a, L in zip(hand, angs, lens):
        bl, fl, sh = feather(b, a, L, 5.3, 13, tongues=3)
        W["primaries"].append(bl)
        W["primaryFlames"] += fl
        W["shafts"].append(sh)
    # A row of small rounded coverts over the base of the primaries.
    for i, (b, a) in enumerate((((50, 54), 168), ((45, 49), 175), ((40, 44), -175),
                                ((36, 39), -160), ((33, 34), -140))):
        bl, _, _ = feather(b, a, 15, 4.2, 12, tongues=0, shaft=False)
        W["covertRow"].append(bl)
    # The shoulder: arm mass from body to wrist, gold rim light on top.
    W["coverts"].append(ribbon(((62, 64), (52, 50), (40, 40), (28, 27)),
                               lambda t: 5.4 * (1 - t) ** 0.7 + 1.6, 16))
    return W


def tail():
    """A train of five leaf-shaped flame plumes: narrow at the root, broad
    through the middle, tapering to a tip that curls outward, each with a
    gold vein and two flame licks at the end."""
    plumes, flames, veins = [], [], []
    runs = [
        ([(64, 84), (54, 98), (38, 106), (30, 122)], [(30, 122), (27, 129), (20, 133), (15, 130)], 5.0),
        ([(64, 84), (66, 100), (88, 104), (96, 120)], [(96, 120), (99, 128), (106, 132), (111, 129)], 5.0),
        ([(64, 84), (58, 102), (48, 116), (46, 132)], [(46, 132), (45, 139), (40, 144), (35, 143)], 5.4),
        ([(64, 84), (70, 102), (80, 116), (82, 132)], [(82, 132), (83, 139), (88, 144), (93, 143)], 5.4),
        ([(64, 84), (61, 104), (68, 122), (64, 142)], [(64, 142), (62.5, 148), (66, 153), (70, 152)], 5.8),
    ]
    prof = lambda W: (lambda t: W * (math.sin(math.pi * min(1, t / 0.9) ** 0.75) ** 0.9) * (0.35 + 0.65 * min(1, t / 0.25)) + 0.3)
    for a, b, w in runs:
        plumes.append(ribbon([tuple(a), tuple(b)], prof(w), 22))
        veins.append(ribbon([tuple(a), tuple(b)], lambda t: 0.5 * (1 - t) + 0.1, 12))
        p = bez(*a, 0.92)
        tang = math.degrees(math.atan2(a[3][1] - a[2][1], a[3][0] - a[2][0]))
        side = -1 if b[3][0] < a[3][0] else 1
        for da, lf, wf in ((30 * side, 11, 2.6), (62 * side, 8, 2.0)):
            a0 = tang + da
            tip = polar(p, a0, lf)
            flames.append(ribbon((p, polar(p, a0 - 14 * side, lf * .4), polar(tip, a0 + 180 + 30 * side, lf * .5), tip),
                                 lambda t, wf=wf: wf * (1 - t) ** 1.2 + 0.03, 6))
    return plumes, flames, veins


def body_parts():
    body = ribbon(((64, 46), (71, 58), (69, 76), (64, 90)),
                  lambda t: 3.6 + 6.8 * math.sin(math.pi * min(1, t * 1.1 + 0.15)) * (1 - t * 0.5), 18)
    neck = ribbon(((65, 54), (57.5, 42), (60.5, 31), (71, 25.5)), lambda t: 5.6 - 1.8 * t, 14)
    head = ellipse(72.5, 25, 6.6, 5.6, -8, 16)
    beak = [(77.6, 21.6), (81.5, 21.6), (85.5, 23), (88.4, 26.2), (88.2, 28.4), (86.6, 28.4),
            (85.6, 27.0), (82.6, 27.6), (79.4, 28.4), (77.4, 27.6)]
    crest = []
    for (tip, c1, c2, w) in (((48, 4), (63, 15), (52, 13), 2.8),
                              ((57, 0), (66, 14), (57, 8), 2.6),
                              ((68, 2), (70, 14), (63, 8), 2.2)):
        crest.append(ribbon(((70, 21), c1, c2, tip), lambda t, w=w: w * (1 - t) ** 0.9 + 0.1, 14))
    chest = ribbon(((65, 50), (70, 58), (68, 66), (65, 72)),
                   lambda t: 3.2 * math.sin(math.pi * t) + 0.2, 12)
    return body, neck, head, beak, crest, chest


# --------------------------------------------------------------------------- #
# Fit, mirror, smooth                                                          #
# --------------------------------------------------------------------------- #

def mirror_poly(poly, cx=64.0):
    return [(2 * cx - x, y) for x, y in poly]


def bbox(polys):
    xs = [x for p in polys for x, _ in p]
    ys = [y for p in polys for _, y in p]
    return min(xs), min(ys), max(xs), max(ys)


def make_fit(polys):
    x0, y0, x1, y1 = bbox(polys)
    k = (128 - 2 * PAD) / max(x1 - x0, y1 - y0)
    # center horizontally on the bird's axis (x=64 stays the axis)
    span_x = max(64 - x0, x1 - 64)
    k = min(k, (64 - PAD) / span_x)
    oy = PAD + ((128 - 2 * PAD) - (y1 - y0) * k) / 2
    return lambda p: (64 + (p[0] - 64) * k, oy + (p[1] - y0) * k), k


def fmt(v):
    return f"{v:.1f}".rstrip("0").rstrip(".") if abs(v) >= 0.05 else "0"


def smooth(poly):
    n = len(poly)
    d = [f"M{fmt(poly[0][0])} {fmt(poly[0][1])}"]
    for i in range(n):
        p0, p1, p2, p3 = poly[(i - 1) % n], poly[i], poly[(i + 1) % n], poly[(i + 2) % n]
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        d.append(f"C{fmt(c1[0])} {fmt(c1[1])} {fmt(c2[0])} {fmt(c2[1])} {fmt(p2[0])} {fmt(p2[1])}")
    return "".join(d) + "Z"


def build_full():
    W = wing_left()
    plumes, tflames, tveins = tail()
    body, neck, head, beak, crest, chest = body_parts()
    groups = dict(W)
    groups.update(tail=plumes, tailFlames=tflames, tailVeins=tveins, crest=crest)
    singles = dict(body=body, neck=neck, head=head, beak=beak, chest=chest)
    allp = [p for v in groups.values() for p in v if p] + list(singles.values())
    allp += [mirror_poly(p) for k in W for p in W[k] if p]
    fit, k = make_fit(allp)
    out = {key: [smooth([fit(q) for q in p]) for p in v if p] for key, v in groups.items()}
    out.update({key: smooth([fit(q) for q in p]) for key, p in singles.items()})
    anchors = {
        "center": fit((64, 60)), "shoulderL": fit(SHOULDER), "shoulderR": fit((128 - SHOULDER[0], SHOULDER[1])),
        "tailRoot": fit(TAIL_ROOT), "head": fit((73, 23)), "eye": fit((74.4, 23.8)),
        "scale": (k, k),
    }
    return out, anchors


def build_small():
    """Bold silhouette for 14-27px: 4 fat feathers a wing, 3 plumes, no flame
    tongues, no strokes — still reads as a bird at 14px."""
    wing = []
    for b, a, ln, w in (((52, 58), 156, 30, 8.0),
                        ((38, 46), -176, 42, 8.0),
                        ((35, 40), -146, 48, 8.0),
                        ((37, 36), -114, 46, 7.6)):
        tip = polar(b, a + 12, ln)
        wing.append(ribbon((b, polar(b, a, ln * .4), polar(tip, a + 200, ln * .3), tip),
                           lambda t, w=w: w * (0.7 + 0.3 * math.sin(math.pi * t)) * (1 - t ** 2.4) + 0.5, 16))
    wing.append(ribbon(((62, 66), (50, 52), (40, 42), (28, 30)), lambda t: 10 * (1 - t) ** .5 + 3, 14))
    tl = [ribbon([a, b], lambda t: 6.2 * math.sin(math.pi * min(1, t / 0.9) ** 0.7) + 1.2, 22) for a, b in (
        (((64, 82), (56, 94), (42, 98), (36, 110)), ((36, 110), (34, 115), (29, 118), (25, 116))),
        (((64, 82), (72, 94), (86, 98), (92, 110)), ((92, 110), (94, 115), (99, 118), (103, 116))),
        (((64, 82), (61, 96), (68, 108), (64, 120)), ((64, 120), (63, 125), (66, 129), (70, 128))))]
    body = ribbon(((64, 44), (72, 58), (70, 76), (64, 92)),
                  lambda t: 5 + 7.5 * math.sin(math.pi * min(1, t * 1.1 + 0.15)) * (1 - t * 0.5), 16)
    neck = ribbon(((65, 54), (56, 42), (59, 30), (71, 24)), lambda t: 7.4 - 2 * t, 12)
    head = ellipse(72.5, 24.5, 8.6, 7.4, -8, 16)
    beak = [(79, 19.5), (84, 19.8), (89.5, 22.5), (92.5, 27.5), (91.4, 29.6), (88.6, 28.2), (84, 28.2), (79, 29.2)]
    crest = [ribbon(((69, 19), (65, 11), (57, 8), (50, 1)), lambda t: 4.4 * (1 - t) + 0.4, 12)]
    groups = dict(wing=wing, tail=tl, crest=crest)
    singles = dict(body=body, neck=neck, head=head, beak=beak)
    allp = [p for v in groups.values() for p in v] + list(singles.values()) + [mirror_poly(p) for p in wing]
    fit, k = make_fit(allp)
    out = {key: [smooth([fit(q) for q in p]) for p in v] for key, v in groups.items()}
    out.update({key: smooth([fit(q) for q in p]) for key, p in singles.items()})
    return out, {"center": fit((64, 62))}


def emit_ts(path):
    full, fa = build_full()
    small, sa = build_small()
    q = json.dumps
    L = ["// GENERATED by web/scripts/phoenix_geometry.py (ribbon geometry fitted to a",
         "// 128-unit viewBox). Left wing only: the right wing is its mirror about",
         "// x=64. ANCHORS are fitted with the same transform (gradient centers,",
         "// wing pivots) so nothing in the TSX hardcodes a fitted coordinate.", "",
         "type P = readonly [number, number]", ""]
    r = lambda p: f"[{fmt(p[0])}, {fmt(p[1])}] as P"
    L.append("export const ANCHORS = {")
    for k_, v in fa.items():
        if k_ != "scale":
            L.append(f"  {k_}: {r(v)},")
    L.append(f"  scale: {fmt(fa['scale'][0] * 100)} / 100,")
    L.append("} as const")
    L.append("")
    L.append("/** Full detail, 28px and up. */")
    L.append("export const FULL = {")
    for k_, v in full.items():
        if isinstance(v, list):
            L.append(f"  {k_}: [")
            for d in v:
                L.append(f"    {q(d)},")
            L.append("  ],")
        else:
            L.append(f"  {k_}: {q(v)},")
    L.append("} as const")
    L.append("")
    L.append("/** Bold silhouette under 28px. */")
    L.append("export const SMALL = {")
    for k_, v in small.items():
        if isinstance(v, list):
            L.append(f"  {k_}: [{', '.join(q(d) for d in v)}],")
        else:
            L.append(f"  {k_}: {q(v)},")
    L.append(f"  center: {r(sa['center'])},")
    L.append("} as const")
    open(path, "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    emit_ts(sys.argv[1])
