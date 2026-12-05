#!/usr/bin/env python3
"""Add the photos behind Tim's judged plastic alerts (Teams cards,
rig/inline/plastic_alert.sql) to the MEO labelling project.

Each alert Tim answered sends its photo to amas/, training only, like
add_plastic_photos.py, and only the tile holding the box is queued:
  - « Plastique »: the box is pre-filled as Plastique (plastic_blobs);
  - « Pas plastique » / « Incertain »: the tile is queued with no Plastique
    box (spot_blobs), to be labelled for what is really there. A cleared alert
    labelled that way is a background example for the next retrain: the chute
    gaps and gloss the detector took for plastic.
Photos already in amas/ or the reference set are skipped; a photo whose
alerts get a verdict later is picked up on the next run.

Needs SGSC_RO_DB_URL (the alerts), SUPABASE_URL and SUPABASE_SERVICE_KEY
(the photos). Then:
    python tile_amas.py
    python sync_amas.py
    python prelabel_amas.py --name meo-nodust-20261026 --new-only
"""

import json
import os
import sys
from pathlib import Path

import psycopg2
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "labelstudio"))
from common import ROOT  # noqa: E402
from pull_amas import product_share  # noqa: E402

AMAS = ROOT / "amas"
INDEX = AMAS / "amas_photos.json"
BUCKET = "vision-band-test-captures"


def main():
    db = psycopg2.connect(os.environ["SGSC_RO_DB_URL"])
    with db.cursor() as c:
        c.execute("""select photo_path, box, verdict, reading_id, created_at
                     from public.plastic_alerts
                     where verdict is not null and photo_path is not null
                     order by photo_path, id""")
        rows = c.fetchall()
    url = os.environ["SUPABASE_URL"].rstrip("/")
    key = os.environ["SUPABASE_SERVICE_KEY"]
    auth = {"Authorization": f"Bearer {key}", "apikey": key}
    ref_file = ROOT / "amas_ref" / "reference.json"
    reference = set(json.loads(ref_file.read_text(encoding="utf-8"))) if ref_file.exists() else set()
    index = json.loads(INDEX.read_text(encoding="utf-8"))

    photos = {}
    for path, box, verdict, reading_id, created_at in rows:
        p = photos.setdefault(Path(path).name, {"path": path, "reading_id": reading_id,
                                                "taken_at": created_at.isoformat(), "alerts": []})
        p["alerts"].append((box, verdict))
    added = skipped = 0
    counts = {}
    for name, p in sorted(photos.items()):
        if name in index or name in reference:
            skipped += 1
            continue
        r = requests.get(f"{url}/storage/v1/object/{BUCKET}/{p['path']}", headers=auth, timeout=60)
        if not r.ok:
            print(f"{name}: photo not fetched ({r.status_code})")
            continue
        (AMAS / name).write_bytes(r.content)
        from PIL import Image
        w, h = Image.open(AMAS / name).size
        plastic, spots = [], []
        for box, verdict in p["alerts"]:
            x0, y0, x1, y1 = box[0] * w, box[1] * h, box[2] * w, box[3] * h
            px = [int(x0), int(y0), max(1, round(x1 - x0)), max(1, round(y1 - y0))]
            (plastic if verdict == "plastique" else spots).append(px)
            counts[verdict] = counts.get(verdict, 0) + 1
        index[name] = {"photo": name, "reading_id": p["reading_id"], "taken_at": p["taken_at"],
                       "lot_number": "", "lab_me_pct": None, "product_share": product_share(AMAS / name),
                       "training_only": True, "plastic_screen": "alerts", "spot_tiles_only": True,
                       **({"plastic_blobs": plastic} if plastic else {}),
                       **({"spot_blobs": spots} if spots else {})}
        added += 1
    INDEX.write_text(json.dumps(index, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{added} alert photos added to {INDEX.name} (training only): "
          + ", ".join(f"{n} {v}" for v, n in sorted(counts.items()))
          + (f"; {skipped} already there or in the reference set" if skipped else ""))


if __name__ == "__main__":
    main()
