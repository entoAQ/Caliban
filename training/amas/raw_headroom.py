#!/usr/bin/env python3
"""Does the raw sensor keep the colour the JPEG loses on bright spots?

White plastic, wheat and larva gloss all come out as the same clipped white
in Ariel's photos: the colour gains (red x2.0, blue x1.8) and the tone curve
push them past 255. With raw_crops on (rig/inline/flashcam.py), Ariel keeps
small raw cut-outs around those spots, the same cut-out of the photo beside
each. This reads them and answers, per spot:

  raw_peak    the brightest raw value in the spot, as a share of the sensor's
              full scale: under ~0.95, the sensor was not full and the colour
              is still there
  clipped     share of the spot's pixels clipped in the JPEG
  r_g, b_g    the spot's colour from the raw (white-balanced with the photo's
              own gains): near 1, 1 for white; wheat should lean red-yellow
              (r_g > 1, b_g < 1)

Writes raw_headroom.csv and raw_headroom.jpg in the folder: each spot as the
photo shows it, and beside it the raw rendered two stops darker, where wheat
and plastic should differ if the colour is there.

Get the cut-outs from Ariel first:
    scp -r ttownshend@172.20.202.99:~/captures/raw_crops <folder>

Usage:
    python raw_headroom.py <folder>
"""

import argparse
import csv
import json
from pathlib import Path

import cv2
import numpy as np

# Where each colour sits in a 2x2 cell, by the format's order.
ORDER = {"RGGB": ((0, 0), (0, 1), (1, 0), (1, 1)), "BGGR": ((1, 1), (0, 1), (1, 0), (0, 0)),
         "GRBG": ((0, 1), (0, 0), (1, 1), (1, 0)), "GBRG": ((1, 0), (0, 0), (1, 1), (0, 1))}


def to_rgb(raw, fmt, bits, black):
    """A Bayer cut-out -> (h/2, w/2, 3) float RGB on 0-1 of full scale, black taken off."""
    r_at, g1_at, g2_at, b_at = ORDER[fmt[1:5]]
    raw = raw.astype(np.float64)
    # Unpacked raw can come left-aligned in 16 bits: then it uses the top bits.
    scale = 65535.0 if raw.max() > (1 << bits) else float((1 << bits) - 1)
    blk = black / 65535.0 * scale        # libcamera gives black levels on a 16-bit scale
    plane = lambda at: raw[at[0]::2, at[1]::2]
    rgb = np.dstack([plane(r_at), (plane(g1_at) + plane(g2_at)) / 2, plane(b_at)])
    return np.clip((rgb - blk) / (scale - blk), 0, None), plane((0, 0)).max() / scale


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    args = ap.parse_args()
    rows, tiles = [], []
    for f in sorted(args.folder.glob("*.npz")):
        z = np.load(f)
        meta = json.loads(str(z["meta"]))
        fmt, bits = str(z["fmt"]), int(z["bits"]) or 12
        black = float((meta.get("SensorBlackLevels") or [4096])[0])
        gr, gb = meta.get("ColourGains") or (2.0, 1.8)
        for k in range(len(z["raw"])):
            raw, jpg = z["raw"][k], z["rgb"][k].astype(int)
            rgb, _ = to_rgb(raw, fmt, bits, black)
            # The spot: where the photo is clipped whitish, at the raw's half size.
            spot = ((jpg.max(axis=2) >= 250) & (jpg.min(axis=2) >= 200))
            spot2 = spot.reshape(spot.shape[0] // 2, 2, spot.shape[1] // 2, 2).any(axis=(1, 3))
            if spot2.sum() < 2:
                continue
            full = raw.astype(np.float64)
            peak = full.max() / (65535.0 if full.max() > (1 << bits) else (1 << bits) - 1)
            wb = rgb * np.array([gr, 1.0, gb])
            core = wb[spot2]
            g = np.maximum(core[:, 1].mean(), 1e-6)
            rows.append({"file": f.stem, "spot": k, "x": int(z["boxes"][k][0]), "y": int(z["boxes"][k][1]),
                         "raw_peak": round(float(peak), 3), "clipped": round(float(spot.mean()), 2),
                         "r_g": round(float(core[:, 0].mean() / g), 3), "b_g": round(float(core[:, 2].mean() / g), 3)})
            # Beside the photo's cut-out: the raw, white-balanced, two stops darker.
            dark = np.clip(wb / 4 * 255 * 2.2, 0, 255).astype(np.uint8)
            dark = cv2.resize(dark, (jpg.shape[1], jpg.shape[0]), interpolation=cv2.INTER_NEAREST)
            pair = np.hstack([jpg.astype(np.uint8), dark])[..., ::-1]
            pair = cv2.resize(pair, None, fx=3, fy=3, interpolation=cv2.INTER_NEAREST)
            cv2.putText(pair, f"{len(rows) - 1} {peak:.2f}", (2, pair.shape[0] - 4), cv2.FONT_HERSHEY_SIMPLEX, .4,
                        (0, 255, 0), 1)
            tiles.append(pair)
    if not rows:
        raise SystemExit("No spots in the cut-outs.")
    with open(args.folder / "raw_headroom.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    per_row = 6
    while len(tiles) % per_row:
        tiles.append(np.zeros_like(tiles[0]))
    sheet = np.vstack([np.hstack(tiles[i:i + per_row]) for i in range(0, min(len(tiles), 120), per_row)])
    cv2.imwrite(str(args.folder / "raw_headroom.jpg"), sheet)
    peaks = np.array([r["raw_peak"] for r in rows])
    print(f"{len(rows)} spots: sensor under 95% of full scale on {np.mean(peaks < 0.95):.0%} "
          f"(median peak {np.median(peaks):.2f}) -- where it is, the colour is in the raw")
    print(f"written {args.folder / 'raw_headroom.csv'} and raw_headroom.jpg (first 120 spots)")


if __name__ == "__main__":
    main()
