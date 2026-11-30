#!/usr/bin/env python3
"""Rank inline chute photos by how likely they are to show plastic, by colour.

No vision model: a first pass so a person only has to look closely at the
likely photos. Two kinds of pixel count as candidate plastic:

  white   bright and nearly colourless (the plant's main plastic)
  colour  strongly saturated and not the product's own orange-brown
          (red, green, blue, purple pieces)

Bright grey and coloured things that are always there -- the steel bar at
the top right, the flash hotspot, stains -- would flag every photo, so a
pixel is ignored where it is a candidate in more than FIXED_SHARE of the
folder's photos. What is left is grouped into blobs; blobs smaller than
MIN_BLOB pixels (larva gloss, specks) are dropped. A photo's score is its
largest white blob and its largest colour blob.

Writes plastic_screen.json in the folder (per photo: scores and blob boxes)
and prints the top of the ranking. training/amas/add_plastic_photos.py then
puts the flagged photos into the MEO project with the blobs pre-filled as
Plastique.

Tuned 2026-11-03 on cycle 1102 (2026-11-02): white plastic clips under the
flash, so a loose "bright and grey" test only finds bare chute on the
brighter photos.

Then each blob is dropped (counted, not listed) when it cannot be a piece to
label (2026-11-10, cycle 1108, where 183 of 187 flagged photos were false):
outside the part tile_amas.py cuts into tiles; on the steel bar; a colour
blob bigger than MAX_COLOUR (a glove or a hand); a white blob whose
brightest pixels are faintly yellow (GLOSS_S: gloss on a pale larva); or the chute around it is
GLINT_V or brighter -- on the over-bright photos bare chute clips like
white plastic, while every real piece lay on darker chute.

Usage:
    python screen_plastic.py ~/inline_labeling/cycle_1102
"""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

SCALE = 2            # work at half size: 666x495 is plenty for pieces this big
FIXED_SHARE = 0.05   # candidate in more than 5% of photos -> part of the scene
MIN_BLOB = 15        # pixels at half size (~60 at full size): pieces seen are ~16x20 px
# Filters added 2026-11-10 from cycle 1108 (2026-11-08): of 187 flagged
# photos only 4 had plastic. Full-size px, 1332x990 frame.
GLINT_V = 210        # chute around a blob this bright or more: glint on bare chute, not a piece
RING = 40            # px around a blob read as its surrounding chute
# Brightness of that chute: the 75th percentile of its pixels, not the median.
# In a dense pile the chute near a blob is mostly larvae's shadows; the
# brighter end still sees the chute in the gaps. On 2026-11-10 bare chute
# showing between piled larvae passed a 20 px median test (209-227 vs <=200);
# 40 px and the 75th percentile: real pieces 203 and below, gaps 218 and up.
CROP_TOP, CROP_LEFT = 0.22, 0.10   # tile_amas.py: above / left of these never becomes a tile
# The steel bar top right runs diagonally from about (1150, 0) to the right
# edge at y ~430. Its upper end is lit on most photos; on 2026-11-10 evening
# its whole length was (936 blobs past the old rectangle, 1100 < x, y < 300).
STEEL_BAR = ((1150, 0), (1332, 430), 70)   # line through the bar, half-width in px
MAX_COLOUR = 5000    # colour blob larger than this: a glove or a hand in the chute
GLOSS_S = 44         # white blob whose clipped core is this saturated or more: gloss on a pale
                     # larva, faintly yellow (45-68), not white plastic (36 and below; 42 on one
                     # piece from 2026-11-03) -- 2026-11-10, 27 gloss vs 13 pieces sorted by eye
# Bare blue chute on thin flow (2026-11-30, cycles 1120-1122: 360 of 369 flagged
# photos): the chute paint sits at S ~85, H ~101, and where the flash falls off
# at the left side patches tip over the colour test's S > 90. A real coloured
# piece is far more saturated than the same-hue pixels around it (lift 82-132
# on the 5 kept 2026-11-02..08); the chute patches lift 5-12 over their own
# surround. Same-hue: hue within HUE_NEAR, S > 40, in the RING band.
COLOUR_LIFT = 40
HUE_NEAR = 10
# Shadow edge (2026-11-30, the next false spot once bare chute was gone: 11 of
# 46 kept 11-20..27): the soft shadow of a falling larva on the blue chute
# reads as saturated blue. Its hue is the chute's (97-100) and it is dark next
# to the lit chute around it: V 0.50-0.70 of that chute's (same hue, S < 90,
# 75th percentile). The two blue pieces found, same hue, were 1.02 and 1.36.
SHADOW_V = 0.75
# Both chute tests apply only to blobs of the chute's own hue (bare chute
# 100-101, shadows 97-100, H in OpenCV's 0-180). Outside it they cut real
# pieces: a red piece on 2026-11-26 lifted only 42 over the red-brown
# larvae around it; green and teal pieces are H 80-92.
CHUTE_HUE = (95, 105)
# Grain (2026-11-30, the main false white spot once Tim had labelled 11-20..29:
# 73 white spots he cleared vs 38 he kept as Plastique): wheat/straw rods are
# long and thin, the plastic found so far mostly chips and flakes, and the
# plastic sticks short (<= 32 px long, 11-02, 11-14, 11-25). A white spot is
# dropped when its pale object -- bright, not strongly coloured, not chute
# blue, connected to the spot, within ROD_REACH px -- is ROD_ELONG times longer
# than wide and ROD_LEN px long or more: 33 of the 73 grain, none of the 38.
# Yellowness would take ~5 more but sits 1-3 points from a real piece.
ROD_ELONG = 2.8
ROD_LEN = 40
ROD_REACH = 90


def masks(img):
    small = cv2.resize(img, None, fx=1 / SCALE, fy=1 / SCALE, interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0].astype(int), hsv[..., 1].astype(int), hsv[..., 2].astype(int)
    # White plastic clips the sensor under the flash (V 254-255 on the pieces
    # found 2026-11-02); the bare chute, even on the brightest photos, peaks
    # around 225. It must also stand out from the chute around it, so a
    # clipped flash hotspot is not white.
    around = cv2.GaussianBlur(hsv[..., 2], (0, 0), 25).astype(int)
    white = (v >= 240) & (s < 60) & (v - around > 30)
    # Colour: saturated and not the product's own orange-brown-yellow. Red
    # must also be bright: dark larvae and pupae are a deep red-brown
    # (H 4-6, V 80-155) and would flag every photo otherwise.
    product = (h >= 8) & (h <= 35)
    red = (h < 8) | (h > 165)
    colour = (s > 90) & ~product & np.where(red, v > 170, v > 110)
    # A band of edge pixels sometimes comes out garbled (a red stripe): ignore
    # the outer few pixels.
    for m in (white, colour):
        m[:4], m[-4:], m[:, :4], m[:, -4:] = False, False, False, False
    return white, colour


def chute_around(img, box):
    """Brightness (V, 75th percentile) of the chute -- low-saturation pixels -- in a
    RING px band around a blob, or None where there is too little chute
    (a blob in a pile of larvae, or a hand)."""
    x, y, w, h = box
    H, W = img.shape[:2]
    x0, y0, x1, y1 = max(0, x - RING), max(0, y - RING), min(W, x + w + RING), min(H, y + h + RING)
    hsv = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    ring = np.ones(hsv.shape[:2], bool)
    ring[y - y0:y - y0 + h, x - x0:x - x0 + w] = False
    chute = ring & (hsv[..., 1] < 60)
    return float(np.percentile(hsv[..., 2][chute], 75)) if chute.sum() > 30 else None


def chute_colour(img, box):
    """-> (hue, lift, darkness) of a colour blob: its median hue; how much more
    saturated it is than the same-hue pixels in a RING px band around it (its
    whole saturation when nothing around shares its hue); its brightness over
    that of the lit same-hue chute around it (inf when there is too little)."""
    x, y, w, h = box
    H, W = img.shape[:2]
    x0, y0, x1, y1 = max(0, x - RING), max(0, y - RING), min(W, x + w + RING), min(H, y + h + RING)
    hsv = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2HSV).astype(int)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    inner = np.zeros(hsv.shape[:2], bool)
    inner[y - y0:y - y0 + h, x - x0:x - x0 + w] = True
    core = inner & (sat > 90)
    if not core.any():
        core = inner
    bh, bs, bv = np.median(hue[core]), np.median(sat[core]), np.median(val[core])
    dh = np.abs(hue - bh)
    near = ~inner & (np.minimum(dh, 180 - dh) <= HUE_NEAR)
    same = near & (sat > 40)
    lift = bs - (np.median(sat[same]) if same.sum() > 30 else 0)
    lit = near & (sat < 90)
    dark = bv / max(np.percentile(val[lit], 75), 1) if lit.sum() > 30 else float("inf")
    return float(bh), float(lift), float(dark)


def pale_object(img, box):
    """-> (length, length / width) of the pale object a white spot is part of
    (minimum-area rectangle), or None when the spot touches none."""
    x, y, w, h = box
    H, W = img.shape[:2]
    R = ROD_REACH
    x0, y0, x1, y1 = max(0, x - R), max(0, y - R), min(W, x + w + R), min(H, y + h + R)
    hsv = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2HSV).astype(int)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    chute = (hue >= 85) & (hue <= 115) & (sat >= 15)
    pale = ((val >= 170) & (sat < 110) & ~chute).astype(np.uint8)
    _, lab, st, _ = cv2.connectedComponentsWithStats(pale, connectivity=8)
    ids = np.unique(lab[y - y0:y - y0 + h, x - x0:x - x0 + w])
    ids = ids[ids > 0]
    if not len(ids):
        return None
    m = lab == ids[np.argmax(st[ids, 4])]
    pts = np.column_stack(np.nonzero(m))[:, ::-1].astype(np.float32)
    _, (a, b), _ = cv2.minAreaRect(pts)
    return max(a, b), max(a, b) / max(1.0, min(a, b))


def why_not(img, blob, kind):
    """-> why a blob is not a candidate piece, or None if it is."""
    x, y, w, h = blob["box"]
    H, W = img.shape[:2]
    cx, cy = x + w / 2, y + h / 2
    if cy < H * CROP_TOP or cx < W * CROP_LEFT:
        return "outside the tiles"
    (bx0, by0), (bx1, by1), half = STEEL_BAR
    if cy <= by1 + half and abs(cx - (bx0 + (bx1 - bx0) * cy / by1)) <= half:
        return "steel bar"
    if kind == "colour" and blob["area"] > MAX_COLOUR:
        return "hand or glove"
    if kind == "colour":
        hue, lift, dark = chute_colour(img, blob["box"])
        if CHUTE_HUE[0] <= hue <= CHUTE_HUE[1]:
            if lift < COLOUR_LIFT:
                return "bare chute (no more saturated than around it)"
            if dark < SHADOW_V:
                return "shadow on the chute"
    if kind == "white":
        core = cv2.cvtColor(img[y:y + h, x:x + w], cv2.COLOR_BGR2HSV)
        bright = core[..., 2] >= 240
        if bright.sum() >= 3 and core[..., 1][bright].mean() >= GLOSS_S:
            return "gloss on a larva"
        rod = pale_object(img, blob["box"])
        if rod and rod[0] >= ROD_LEN and rod[1] >= ROD_ELONG:
            return "grain rod (long and thin)"
    v = chute_around(img, blob["box"])
    if v is None:
        return "no chute around (hand or pile)"
    if v >= GLINT_V:
        return "glint on bright chute"
    return None


def blobs(mask):
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    out = []
    for i in range(1, n):
        x, y, w, h, a = stats[i]
        if a >= MIN_BLOB:
            out.append({"area": int(a) * SCALE * SCALE,
                        "box": [int(x) * SCALE, int(y) * SCALE, int(w) * SCALE, int(h) * SCALE]})
    return sorted(out, key=lambda b: -b["area"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--top", type=int, default=40)
    args = ap.parse_args()

    files = sorted(args.folder.glob("*.jpg"))
    cache, wsum, csum = {}, None, None
    for f in files:
        img = cv2.imread(str(f))
        if img is None:
            continue
        w, c = masks(img)
        cache[f.name] = (np.packbits(w), np.packbits(c), w.shape)
        wsum = w.astype(np.int32) if wsum is None else wsum + w
        csum = c.astype(np.int32) if csum is None else csum + c
    n = len(cache)
    wfixed, cfixed = wsum > FIXED_SHARE * n, csum > FIXED_SHARE * n
    # Grow the fixed areas a little: their edges flicker with the flow.
    k = np.ones((7, 7), np.uint8)
    wfixed = cv2.dilate(wfixed.astype(np.uint8), k).astype(bool)
    cfixed = cv2.dilate(cfixed.astype(np.uint8), k).astype(bool)
    cv2.imwrite(str(args.folder / "plastic_fixed_mask.png"),
                np.dstack([cfixed * 255, wfixed * 255, np.zeros_like(wsum)]).astype(np.uint8))

    result, dropped = {}, {}
    for name, (wp, cp, shape) in cache.items():
        size = shape[0] * shape[1]
        w = np.unpackbits(wp)[:size].reshape(shape).astype(bool) & ~wfixed
        c = np.unpackbits(cp)[:size].reshape(shape).astype(bool) & ~cfixed
        wb, cb = blobs(w), blobs(c)
        if wb or cb:
            img = cv2.imread(str(args.folder / name))
            kept = {}
            for kind, bl in (("white", wb), ("colour", cb)):
                kept[kind] = []
                for b in bl:
                    reason = why_not(img, b, kind)
                    if reason:
                        dropped[reason] = dropped.get(reason, 0) + 1
                    else:
                        kept[kind].append(b)
            wb, cb = kept["white"], kept["colour"]
        result[name] = {"white": wb[0]["area"] if wb else 0, "colour": cb[0]["area"] if cb else 0,
                        "white_blobs": wb[:5], "colour_blobs": cb[:5]}
    (args.folder / "plastic_screen.json").write_text(json.dumps(result, indent=1), encoding="utf-8")

    print("dropped: " + ", ".join(f"{n} {k}" for k, n in sorted(dropped.items(), key=lambda kv: -kv[1])))
    for key in ("white", "colour"):
        ranked = sorted(result.items(), key=lambda kv: -kv[1][key])
        hits = sum(1 for _, r in ranked if r[key])
        print(f"\n{key}: {hits} of {n} photos have a blob")
        for name, r in ranked[:args.top]:
            if r[key]:
                print(f"  {name}  {r[key]:6d} px")


if __name__ == "__main__":
    main()
