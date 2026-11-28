#!/usr/bin/env python3
"""Keep the labelling queue short: park the unlabelled tiles you won't get to.

Takes every unlabelled tile (no submitted label, no draft) out of the Label
Studio queue except:
    - the lots given on the command line,
    - photos marked "diagnostic" in amas_photos.json,
    - plastic-harvest photos (training_only in tiles.json).
Parked tiles are listed in amas/tiles/parked.json, which sync_amas.py skips,
so they don't come back; their task data and pre-filled boxes are saved in
amas/tiles/parked_tasks.json. Tile files stay on disk, labelled tiles are
never touched.

--unpark puts parked tiles back in the queue (with their pre-filled boxes):
the lots given, or every parked tile with --all.

Usage (Label Studio open, between labelling sessions):
    python park_amas.py 20261113-BB03 20261113-BB04          # park the rest
    python park_amas.py --dry-run 20261113-BB03              # counts only
    python park_amas.py --unpark 20261106-BB07
    python park_amas.py --unpark --all
"""

import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "labelstudio"))
from common import ls  # noqa: E402
from sync_amas import AMAS, find_project  # noqa: E402

PARKED = AMAS / "tiles" / "parked.json"
SAVED = AMAS / "tiles" / "parked_tasks.json"


def load(path, empty):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else empty


def all_tasks(pid):
    tasks, page = [], 1
    while True:
        resp = ls("GET", "/api/tasks", project=pid, page=page, page_size=100, fields="all")
        batch = resp["tasks"] if isinstance(resp, dict) else resp
        tasks += batch
        if len(batch) < 100:
            return tasks
        page += 1


def unlabelled(t):
    return not (t.get("total_annotations") or t.get("annotations") or t.get("drafts")
                or t.get("draft_exists") or t.get("cancelled_annotations"))


def main():
    args = sys.argv[1:]
    if not args or "-h" in args or "--help" in args:
        raise SystemExit(__doc__)
    dry = "--dry-run" in args
    unpark = "--unpark" in args
    every = "--all" in args
    lots = {a for a in args if not a.startswith("--")}
    pid = find_project()
    index = load(AMAS / "tiles" / "tiles.json", {})
    photos = load(AMAS / "amas_photos.json", {})
    parked, saved = set(load(PARKED, [])), load(SAVED, {})

    if unpark:
        back = sorted(t for t in parked if every or index.get(t, {}).get("lot_number") in lots)
        print(f"{len(back)} parked tiles to put back")
        if dry or not back:
            return
        new = [saved[t] for t in back if t in saved]
        for i in range(0, len(new), 500):
            ls("POST", f"/api/projects/{pid}/import", new[i:i + 500])
        PARKED.write_text(json.dumps(sorted(parked - set(back))), encoding="utf-8")
        print(f"Put back {len(new)} tiles ({len(back) - len(new)} had no saved task; sync_amas.py adds those)")
        return

    def keep(t):
        d = index.get(t["data"].get("tile"), {})
        return (d.get("lot_number") in lots or d.get("training_only")
                or "diagnostic" in photos.get(t["data"].get("photo"), {}))

    todo = [t for t in all_tasks(pid) if unlabelled(t)]
    go = [t for t in todo if not keep(t)]
    kept = Counter(index.get(t["data"].get("tile"), {}).get("lot_number") or "plastic harvest"
                   for t in todo if keep(t))
    print(f"{len(todo)} unlabelled tiles: keeping {len(todo) - len(go)}, parking {len(go)}")
    for lot, n in sorted(kept.items()):
        print(f"  keep {lot:16s} {n:4d}")
    if dry or not go:
        return
    for t in go:
        preds = [p for p in (t.get("predictions") or []) if isinstance(p, dict)][-1:]
        saved[t["data"]["tile"]] = {"data": t["data"], "predictions": [
            {"result": p["result"], "model_version": p.get("model_version"), "score": p.get("score")}
            for p in preds]}
    # Saved before anything is deleted, so an interrupted run loses nothing.
    SAVED.write_text(json.dumps(saved), encoding="utf-8")
    PARKED.write_text(json.dumps(sorted(parked | {t["data"]["tile"] for t in go})), encoding="utf-8")
    ids = [t["id"] for t in go]
    for i in range(0, len(ids), 500):
        ls("POST", "/api/dm/actions", {"selectedItems": {"all": False, "included": ids[i:i + 500]}},
           id="delete_tasks", project=pid)
    print(f"Parked {len(go)} tiles (list: {PARKED.name}, tasks saved in {SAVED.name})")


if __name__ == "__main__":
    main()
