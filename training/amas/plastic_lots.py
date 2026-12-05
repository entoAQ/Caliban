#!/usr/bin/env python3
"""Does the detector's Plastique class find the lots the lab finds plastic in?

For every lot with a lab plastic count (test plastic_nc) bagged between
--start and --end, runs Ariel's detector (rig/inline/meo_detect.py, the
model in rig/inline/models/ unless --name, chute-gap filter included) over
the probe window's photos -- the last 45 minutes of the bag, the part the
lab sample comes from -- and counts the Plastique boxes per 100 photos, at
each score cut. A piece in the lab's ~1 L sample is rare, so a lot is
expected to show only as a few boxes in a whole window, not one per photo.

Photos come from the cache lot_estimate.py fills (INLINE_LABELING_DIR/amas/
all/; Supabase keeps them only a few days); a photo not cached is skipped,
and the number measured is shown per lot. Results are saved as
amas/plastic_lots.json, boxes included, for a second look without re-running.

Usage:
    python plastic_lots.py --start 2026-11-24 --end 2026-11-30
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "labelstudio"))
sys.path.insert(0, str(HERE.parents[1] / "rig" / "inline"))
from common import ROOT, http  # noqa: E402
from lot_estimate import CACHE, fetch_lots  # noqa: E402

CUTS = (0.2, 0.3, 0.5)


def lab_plastic(url, auth, lot_numbers):
    """{lot_number: latest non-superseded plastic_nc} (estimates left out)."""
    def rest(table, params):
        return http("GET", f"{url}/rest/v1/{table}?{urllib.parse.urlencode(params)}", auth)
    test = rest("test_definitions", [("select", "id"), ("code", "eq.plastic_nc")])[0]["id"]
    lots = {}
    for i in range(0, len(lot_numbers), 200):
        lots.update({l["id"]: l["lot_number"] for l in rest("lots", [
            ("select", "id,lot_number"), ("lot_number", "in.(%s)" % ",".join(lot_numbers[i:i + 200]))])})
    out = {}
    ids = list(lots)
    for i in range(0, len(ids), 200):
        for r in rest("test_results", [
                ("select", "lot_id,result_value,notes"), ("test_id", f"eq.{test}"), ("is_superseded", "is.false"),
                ("lot_id", "in.(%s)" % ",".join(ids[i:i + 200])), ("order", "created_at.desc")]):
            if (r.get("notes") or "").strip().lower().startswith("estimation"):
                continue
            out.setdefault(lots[r["lot_id"]], r["result_value"])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--start", required=True, help="first bagging day, YYYY-MM-DD")
    ap.add_argument("--end", required=True, help="last bagging day, YYYY-MM-DD")
    ap.add_argument("--name", help="a run in amas_runs/ instead of Ariel's model")
    args = ap.parse_args()

    url = os.environ["SUPABASE_URL"].rstrip("/")
    key = os.environ["SUPABASE_SERVICE_KEY"]
    auth = {"apikey": key, "Authorization": f"Bearer {key}"}
    start, end = args.start.replace("-", ""), args.end.replace("-", "")
    lots = [l for l in fetch_lots(url, auth) if start <= l["lot"][:8] <= end]
    lab = lab_plastic(url, auth, [l["lot"] for l in lots])
    lots = [l for l in lots if lab.get(l["lot"]) is not None]

    import meo_detect
    if args.name:
        meo_detect.use(ROOT / "amas_runs" / args.name / "ariel" / "meo.onnx")
    meo_detect.MAX_BOXES = 10 ** 6
    meo_detect.CONF = min(meo_detect.CONF, min(CUTS))
    t0, results = time.monotonic(), []
    print(f"{len(lots)} lots with a lab plastic count, {args.start}..{args.end}")
    print(f"{'lot':15s} {'lab':>4s} {'photos':>7s}  " + "  ".join(f"per100>={c}" for c in CUTS) + "  chute-dropped")
    for lot in lots:
        paths = [CACHE / Path(p).name for _, g in lot["readings"] for p in g]
        paths = [p for p in paths if p.exists()]
        boxes, chute = [], 0
        for p in paths:
            pl = meo_detect.measure(str(p), extras=False)["plastique"]
            boxes += [[p.name] + b for b in pl["boxes"]]
            chute += pl.get("chute", 0)
        n = len(paths)
        rates = [100 * sum(1 for b in boxes if b[5] >= c) / n if n else 0 for c in CUTS]
        print(f"{lot['lot']:15s} {lab[lot['lot']]:4.0f} {n:7d}  " + "  ".join(f"{r:10.2f}" for r in rates)
              + f"  {chute:6d}", flush=True)
        results.append({"lot": lot["lot"], "lab": lab[lot["lot"]], "photos": n, "boxes": boxes, "chute": chute})
    (ROOT / "amas" / "plastic_lots.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    for label, keep in (("lab plastic", lambda l: l["lab"] > 0), ("lab clean", lambda l: l["lab"] == 0)):
        g = [l for l in results if keep(l) and l["photos"]]
        ph = sum(l["photos"] for l in g)
        if ph:
            print(f"{label}: {len(g)} lots, {ph} photos, per 100 photos "
                  + ", ".join(f">={c}: {100 * sum(1 for l in g for b in l['boxes'] if b[5] >= c) / ph:.2f}"
                              for c in CUTS))
    print(f"{time.monotonic() - t0:.0f} s")


if __name__ == "__main__":
    main()
