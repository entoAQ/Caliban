#!/usr/bin/env python3
"""Add the photos the colour check flagged for plastic to the MEO project.

Takes a folder already screened by training/labelstudio/screen_plastic.py
(e.g. ~/inline_labeling/cycle_1102, the 2026-11-02 production cycle) and
copies the photos it flagged -- a white or coloured blob -- into amas/, listed
in amas_photos.json as training only (no lot, no lab: like pull_amas.py
--training, they never enter the per-lot check or the val split). Each
carries its blobs (plastic_blobs, whole-photo px [x, y, w, h]), which
tile_amas.py cuts to the tiles and sync_amas.py / prelabel_amas.py pre-fill
as Plastique boxes.

Only the tiles with a spot go into the queue (Tim, 2026-11-10: the rest of
such a photo is just more of the same day's MEO). A queued tile is still
labelled for everything on it, MEO and all. --whole-photos queues all six
tiles, as for cycle_1102 (2026-11-02).

Then:
    python tile_amas.py
    python sync_amas.py
    python prelabel_amas.py --name meo-nodust-20261026 --new-only

Usage:
    python add_plastic_photos.py ~/inline_labeling/cycle_1102
    python add_plastic_photos.py ~/inline_labeling/cycle_1102 --min-px 200
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "labelstudio"))
from common import ROOT  # noqa: E402
from pull_amas import product_share  # noqa: E402

AMAS = ROOT / "amas"
INDEX = AMAS / "amas_photos.json"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--min-px", type=int, default=0,
                    help="only photos whose largest blob is at least this many px (default: any flagged)")
    ap.add_argument("--whole-photos", action="store_true",
                    help="queue all six tiles of a flagged photo, not only those with a spot")
    args = ap.parse_args()
    folder = args.folder.expanduser()

    screen = json.loads((folder / "plastic_screen.json").read_text(encoding="utf-8"))
    mpath = folder / "manifest.json"
    manifest = {m["file"]: m for m in json.loads(mpath.read_text(encoding="utf-8"))} if mpath.exists() else {}
    ref_file = ROOT / "amas_ref" / "reference.json"
    reference = set(json.loads(ref_file.read_text(encoding="utf-8"))) if ref_file.exists() else set()
    index = json.loads(INDEX.read_text(encoding="utf-8"))

    added = skipped = 0
    for name, r in sorted(screen.items()):
        if max(r["white"], r["colour"]) <= max(args.min_px - 1, 0):
            continue
        if name in index or name in reference:
            skipped += 1
            continue
        shutil.copyfile(folder / name, AMAS / name)
        m = manifest.get(name, {})
        index[name] = {"photo": name, "reading_id": m.get("lot_number_text", Path(name).stem),
                       "taken_at": m.get("created_at"), "lot_number": "", "lab_me_pct": None,
                       "product_share": product_share(AMAS / name),
                       "training_only": True, "plastic_screen": folder.name,
                       **({} if args.whole_photos else {"spot_tiles_only": True}),
                       "plastic_blobs": [b["box"] for b in r["white_blobs"] + r["colour_blobs"]]}
        added += 1
    INDEX.write_text(json.dumps(index, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{added} flagged photos added to {INDEX.name} (training only)"
          + (f", {skipped} already there or in the reference set" if skipped else ""))


if __name__ == "__main__":
    main()
