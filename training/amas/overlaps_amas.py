#!/usr/bin/env python3
"""One piece, one box: find tiles where two boxes cover the same piece.

With the boxes' light fill (opacity 0.15) a box lying on another one of a
different class looks like a single box in Label Studio, so the piece is
labelled twice -- e.g. MEO and Peau -- and nobody sees it. The model's
pre-fills did this (MEO + Peau on the same larva, overlap 0.95; 5 pairs in
the queue on 2026-11-10), prelabel_amas.py now drops them, and
export_amas.py leaves any tile that still has such a pair out of the
training set. This lists them, to fix in Label Studio.

Two boxes cover the same piece when their overlap (intersection over union)
is SAME or more, whatever their classes.

Usage:
    python overlaps_amas.py          # submitted tiles with a doubled piece, with links
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "labelstudio"))

SAME = 0.5   # intersection over union


def iou(a, b):
    """a, b = (x0, y0, x1, y1) -> intersection over union"""
    i = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i
    return i / u if u > 0 else 0.0


def doubled(result):
    """A Label Studio result -> [(class, class, iou)] for each pair of boxes
    covering the same piece."""
    boxes = [(r["value"]["rectanglelabels"][0],
              (r["value"]["x"], r["value"]["y"],
               r["value"]["x"] + r["value"]["width"], r["value"]["y"] + r["value"]["height"]))
             for r in result if r.get("type") == "rectanglelabels"]
    return [(boxes[i][0], boxes[j][0], round(iou(boxes[i][1], boxes[j][1]), 2))
            for i in range(len(boxes)) for j in range(i + 1, len(boxes))
            if iou(boxes[i][1], boxes[j][1]) >= SAME]


def main():
    from common import LS_URL, ls
    from sync_amas import find_project
    pid = find_project()
    if pid is None:
        raise SystemExit("No MEO project: run sync_amas.py first.")
    n = 0
    for t in ls("GET", f"/api/projects/{pid}/export", exportType="JSON"):
        anns = [a for a in t.get("annotations", []) if not a.get("was_cancelled")]
        if anns and (pairs := doubled(anns[-1]["result"])):
            n += 1
            print(f"{LS_URL}/projects/{pid}/data?task={t['id']}  {t['data'].get('tile')}  "
                  + ", ".join(f"{a} + {b} ({o})" for a, b, o in pairs))
    print(f"{n} submitted tiles with a piece boxed twice" + (": fix and resubmit them" if n else ""))


if __name__ == "__main__":
    main()
