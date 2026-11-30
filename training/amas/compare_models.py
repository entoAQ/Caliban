#!/usr/bin/env python3
"""Score a newly trained MEO detector against the one on Ariel, on the same lots.

Each model's lot table comes from lot_estimate.py (amas_runs/<name>/lots.json):
lab ME% against the probe window, scaled by the model's own fitted scale. Only
lots that are blind to both models and have a lab result and at least
MIN_READINGS readings count -- a lot one of them trained on would flatter it.

The live model is the version in rig/inline/models/meo.json. Its table is
(re)made first (lot_estimate.py, about 10 minutes) if this laptop has none, or
if it lacks lab lots the new model's table has.

The verdict is taken on the core lots, not all of them (Tim, 2026-11-30): a
small share of lots carries much of the miss -- on meo-20261120-1645's 200
blind lots the worst 15% carried 42% of it (mean 1.85 over all, 1.27 without
them), bunched by day (11-02, 11-03, 11-06): the day or the lab sample, not
something a retrain fixes, yet enough to decide a verdict on their own. A lot
is left out when the average of the two models' misses on it is in the worst
TRIM share -- ranked on both, so neither model gets to drop the lots it alone
misses. The new model is better only if it misses less on average on the core
lots and puts no fewer of them in the right band. The full set's scores and
the left-out lots are printed too. Writes amas_runs/<new>/compare.json.

Usage:
    python compare_models.py --name meo-20261019-1653
"""

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "labelstudio"))
from common import ROOT  # noqa: E402
from lot_estimate import band  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
MIN_READINGS = 3
TRIM = 0.15   # share of lots, worst by both models' average miss, left out of the verdict


def table(name, need=()):
    f = ROOT / "amas_runs" / name / "lots.json"
    if not f.exists() or not set(need) <= {r["lot"] for r in json.loads(f.read_text(encoding="utf-8"))["lots"]}:
        if not (ROOT / "amas_runs" / name / "ariel" / "meo.onnx").exists():
            sys.exit(f"No lot table or model for {name} in {ROOT / 'amas_runs'}.")
        print(f"No up-to-date lot table for {name}; running lot_estimate.py on it (about 10 minutes)...", flush=True)
        subprocess.run([sys.executable, str(Path(__file__).with_name("lot_estimate.py")), "--name", name],
                       check=True, stdout=subprocess.DEVNULL)
    return {r["lot"]: r for r in json.loads(f.read_text(encoding="utf-8"))["lots"]}


def score(t, lots, lab):
    # Against one lab value per lot (the newer table's): a result that came
    # in after the older table was made is None there.
    m = [t[k]["estimate"] - lab[k] for k in lots]
    return {"miss": round(statistics.mean(map(abs, m)), 2), "median": round(statistics.median(map(abs, m)), 2),
            "bias": round(statistics.mean(m), 2), "band": sum(band(t[k]["estimate"]) == band(lab[k]) for k in lots)}


def show(title, rows, n):
    print(title)
    print(f"  {'model':26s} {'average miss':>12s} {'median':>7s} {'bias':>7s} {'right band':>11s}")
    for nm, s in rows:
        print(f"  {nm:26s} {s['miss']:12.2f} {s['median']:7.2f} {s['bias']:+7.2f} {s['band']:6d}/{n}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--name", required=True, help="the new model's run name")
    ap.add_argument("--live", help="the model to beat (default: rig/inline/models/meo.json)")
    args = ap.parse_args()
    live = args.live or json.loads(
        (REPO / "rig" / "inline" / "models" / "meo.json").read_text(encoding="utf-8-sig"))["version"]
    if live == args.name:
        sys.exit(f"{args.name} is already the model in rig/inline/models.")

    new = table(args.name)
    old = table(live, [k for k, r in new.items() if r["lab"] is not None])
    lots = sorted(k for k in new if k in old
                  and new[k]["used"] == "BLIND" and old[k]["used"] == "BLIND" and new[k]["lab"] is not None
                  and new[k]["readings"] >= MIN_READINGS and old[k]["readings"] >= MIN_READINGS)
    if not lots:
        sys.exit("No lot is blind to both models with a lab result.")
    lab = {k: new[k]["lab"] for k in lots}
    both = {k: (abs(new[k]["estimate"] - lab[k]) + abs(old[k]["estimate"] - lab[k])) / 2 for k in lots}
    out = set(sorted(lots, key=both.get)[len(lots) - round(len(lots) * TRIM):])
    core = [k for k in lots if k not in out]
    s_new, s_old = score(new, core, lab), score(old, core, lab)
    f_new, f_old = score(new, lots, lab), score(old, lots, lab)
    better = s_new["miss"] < s_old["miss"] and s_new["band"] >= s_old["band"]
    closer = sum(abs(new[k]["estimate"] - lab[k]) < abs(old[k]["estimate"] - lab[k]) for k in core)

    print(f"\n{len(lots)} lots blind to both, lab ME% against the probe window.")
    show(f"\nCore lots ({len(core)}; the verdict):",
         ((f"{live} (Ariel)", s_old), (f"{args.name} (new)", s_new)), len(core))
    print(f"  new model closer on {closer} of {len(core)} core lots")
    show(f"\nAll lots ({len(lots)}; for reference):",
         ((f"{live} (Ariel)", f_old), (f"{args.name} (new)", f_new)), len(lots))
    print(f"\n  {'lot':15s} {'lab':>6s} {'Ariel':>7s} {'new':>7s}")
    for k in lots:
        print(f"  {k:15s} {new[k]['lab']:6.2f} {old[k]['estimate']:7.2f} {new[k]['estimate']:7.2f}"
              + ("   left out (worst for both)" if k in out else ""))
    print(f"\nVERDICT: {args.name} is {'BETTER' if better else 'NOT better'} than {live} on the core lots.")
    (ROOT / "amas_runs" / args.name / "compare.json").write_text(json.dumps(
        {"live": live, "lots": lots, "left_out": sorted(out), "trim": TRIM,
         "live_score": s_old, "new_score": s_new, "live_score_all": f_old, "new_score_all": f_new,
         "new_closer": closer, "better": better}, indent=1),
        encoding="utf-8")


if __name__ == "__main__":
    main()
