#!/usr/bin/env python3
"""Export the MEO boxes: a YOLO detection set and the per-lot check.

Works tile by tile: every submitted tile not ticked Inutilisable counts,
whether or not the rest of its photo is done. Writes to
INLINE_LABELING_DIR/amas_yolo/:

    images/{train,val}/, labels/{train,val}/, data.yaml
        the tiles, classes 0 MEO, 1 Peau, 2 Incertain, 3 Bicolore, 4 Poussière,
        5 Plastique. Split by lot (every
        4th lot in packaging order to val), so val tiles never share a lot
        with training ones.
    lots.csv
        per lot: tiles labelled, MEO pieces, sum(MEO box area) / sum(product
        area) in %, lab ME%. This is the test of the whole idea before any
        model is trained: if hand-boxed MEO does not follow the lab, a model
        copying it will not either.

A tile with a piece boxed twice (overlaps_amas.py) is left out and listed,
to fix in Label Studio.

With --no-dust, Poussière boxes are left out (the tiles still go in), so
the model gets no dust class to move MEO into and dust is left to Ariel's
dust mask (meo_detect.Background, inline_settings.dust_mask). The class list
stays the same, so the model's outputs line up either way.

Usage:
    python export_amas.py
    python export_amas.py --no-dust
"""

import argparse

import csv
import json
import math
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "labelstudio"))
from common import LS_URL, ROOT, ls  # noqa: E402
from overlaps_amas import doubled  # noqa: E402
from sync_amas import AMAS, EXCLUDED_LOTS, FIRST_LOT, NO_FIT_LOTS, find_project  # noqa: E402

CLASSES = ["MEO", "Peau", "Incertain", "Bicolore", "Poussière", "Plastique"]
TILES = AMAS / "tiles"
OUT = ROOT / "amas_yolo"



def upright(v, tw, th):
    """A Label Studio rectangle -> (x0, y0, x1, y1) as fractions of the tile.
    A box turned in Label Studio (Alt-drag) has "rotation": degrees clockwise
    about its top-left corner (x, y); YOLO only takes upright boxes, so it
    becomes the upright box around its four corners. Read as if unturned (as
    until 2026-11-14), a turned box sat in the wrong place."""
    x, y = v["x"] / 100 * tw, v["y"] / 100 * th
    w, h = v["width"] / 100 * tw, v["height"] / 100 * th
    a = math.radians(v.get("rotation") or 0)
    c, s = math.cos(a), math.sin(a)
    xs = [x + px * c - py * s for px, py in ((0, 0), (w, 0), (w, h), (0, h))]
    ys = [y + px * s + py * c for px, py in ((0, 0), (w, 0), (w, h), (0, h))]
    return (max(0.0, min(xs) / tw), max(0.0, min(ys) / th), min(1.0, max(xs) / tw), min(1.0, max(ys) / th))

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--no-dust", action="store_true", help="leave the Poussière boxes out")
    args = ap.parse_args()
    pid = find_project()
    if pid is None:
        raise SystemExit("No MEO project: run sync_amas.py first.")
    index = json.loads((TILES / "tiles.json").read_text(encoding="utf-8"))
    tasks = ls("GET", f"/api/projects/{pid}/export", exportType="JSON")

    first = {}
    for d in (d for d in index.values() if d["lot_number"] >= FIRST_LOT):
        first[d["lot_number"]] = min(first.get(d["lot_number"], d["taken_at"]), d["taken_at"])
    order = sorted(first, key=first.get)
    val_lots = set(order[3::4])
    if OUT.exists():
        shutil.rmtree(OUT)
    for sub in ("images/train", "images/val", "labels/train", "labels/val"):
        (OUT / sub).mkdir(parents=True)

    per_lot, skipped = {}, []
    for t in tasks:
        anns = [a for a in t.get("annotations", []) if not a.get("was_cancelled")]
        name = t["data"].get("tile")
        if not anns or name not in index:
            continue
        res = anns[-1]["result"]
        if any("Inutilisable" in r["value"].get("choices", []) for r in res):
            continue
        d = index[name]
        # Lots before FIRST_LOT: their boxes are as good as any for training,
        # only their lot assignment is not trusted -- so train, never val,
        # and left out of the per-lot check.
        early = d["lot_number"] < FIRST_LOT or d.get("lab_me_pct") is None or d["lot_number"] in NO_FIT_LOTS
        if d["lot_number"] in EXCLUDED_LOTS:
            continue
        # One piece, one box: a piece boxed twice (e.g. MEO + Peau, the top
        # box hiding the other) would teach both classes. Left out until fixed.
        if pairs := doubled(res):
            skipped.append(f"{LS_URL}/projects/{pid}/data?task={t['id']}  "
                           + ", ".join(f"{a} + {b} ({o})" for a, b, o in pairs))
            continue
        boxes = [r for r in res if r["type"] == "rectanglelabels"
                 and not (args.no_dust and r["value"]["rectanglelabels"][0] == "Poussière")]
        split = "val" if d["lot_number"] in val_lots and not early else "train"
        shutil.copy2(TILES / name, OUT / "images" / split / name)
        lines, meo_px, n_meo = [], 0.0, 0
        for r in boxes:
            v = r["value"]
            cls = CLASSES.index(v["rectanglelabels"][0])
            x0, y0, x1, y1 = upright(v, d["width"], d["height"])
            w, h = x1 - x0, y1 - y0
            lines.append(f"{cls} {x0 + w / 2:.6f} {y0 + h / 2:.6f} {w:.6f} {h:.6f}")
            if cls == 0:
                n_meo += 1
                meo_px += w * h * d["width"] * d["height"]
        (OUT / "labels" / split / (Path(name).stem + ".txt")).write_text("\n".join(lines), encoding="utf-8")

        if early:
            continue
        s = per_lot.setdefault(d["lot_number"], {"lab": d["lab_me_pct"], "n": 0, "meo": 0, "area": 0.0, "prod": 0})
        s["n"] += 1
        s["meo"] += n_meo
        s["area"] += meo_px
        s["prod"] += d["product_px"]

    (OUT / "data.yaml").write_text(
        f"path: {OUT.as_posix()}\ntrain: images/train\nval: images/val\nnames:\n"
        + "".join(f"  {i}: {c}\n" for i, c in enumerate(CLASSES)), encoding="utf-8")
    with open(OUT / "lots.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["lot", "tiles", "meo", "meo_area_over_product_pct", "lab_me_pct", "split"])
        for lot in order:
            if lot in per_lot:
                s = per_lot[lot]
                ratio = 100 * s["area"] / s["prod"] if s["prod"] else 0
                w.writerow([lot, s["n"], s["meo"], f"{ratio:.2f}", s["lab"], "val" if lot in val_lots else "train"])
                print(f"{lot}  {s['n']:4d} tiles  {s['meo']:4d} MEO  ratio {ratio:6.2f}%  lab {s['lab']:5.2f}")
    if skipped:
        print(f"Left out {len(skipped)} tiles with a piece boxed twice -- fix and resubmit:")
        print("\n".join("  " + s for s in skipped))
    print(f"Written to {OUT}")


if __name__ == "__main__":
    main()
