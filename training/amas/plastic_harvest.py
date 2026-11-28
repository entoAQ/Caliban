#!/usr/bin/env python3
"""Screen every production day for plastic and queue the pieces found.

Plastic is rare -- a handful of pieces a day among 1000-2000 photos, 4 of
2103 on 2026-11-08 -- so labelling photos picked at random never meets it.
This goes through the inline photos day by day instead:

  1. downloads a day's photos from Supabase (vision_band_estimates,
     source inline, the review copies in Storage) to
     INLINE_LABELING_DIR/cycle_MMDD/, with manifest.json;
  2. screens them (training/labelstudio/screen_plastic.py: colour check,
     glint / steel bar / hands dropped);
  3. adds the photos with a spot (add_plastic_photos.py: only the tiles
     with a spot are queued);
  4. deletes the day's photos (~350 MB a day), keeping plastic_screen.json,
     which marks the day as done;

then, if Label Studio is up, cuts the tiles, syncs, pre-fills them with the
live model and puts them at the front of the queue (reorder_amas.py). If it
is not, it leaves amas/plastic_pending and start_meo.ps1 does that part the
next time labelling starts (--queue-only).

Days run in America/Toronto time, from the box rebuild (sync_amas
CURRENT_LOOK: older photos never enter the queue) to yesterday. A day is
only screened once it is over. The few false spots left (gloss on pale
larvae) go in too: the labeller deletes a wrong Plastique pre-fill.

Needs SUPABASE_URL and SUPABASE_SERVICE_KEY in the environment.

Usage:
    python plastic_harvest.py               # every day not screened yet
    python plastic_harvest.py --days 3      # only the last 3 days
    python plastic_harvest.py --queue-only  # just queue what was added earlier
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "labelstudio"))
from common import LS_URL, ROOT, http  # noqa: E402
from sync_amas import AMAS, CURRENT_LOOK  # noqa: E402

TZ = ZoneInfo("America/Toronto")
BUCKET = "vision-band-test-captures"   # app/main.py BAND_TEST_CAPTURE_BUCKET
PENDING = AMAS / "plastic_pending"
SCREEN = HERE.parent / "labelstudio" / "screen_plastic.py"


def supabase():
    url = os.environ["SUPABASE_URL"].rstrip("/")
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return url, {"apikey": key, "Authorization": f"Bearer {key}"}


def pull_day(day, folder):
    """Download one local day's inline photos -> number of photos."""
    url, auth = supabase()
    start = datetime(day.year, day.month, day.day, tzinfo=TZ)
    end = start + timedelta(days=1)
    # Not before the box rebuild: the old blue-grey chute reads as "colour"
    # and sync_amas.py would drop those tiles anyway (24 Oct: 16 flagged, none plastic).
    start = max(start, datetime.fromisoformat(CURRENT_LOOK.replace("Z", "+00:00")))
    rows, offset = [], 0
    while True:
        q = urllib.parse.urlencode([
            ("select", "lot_number_text,created_at,storage_path,operator_instruction"),
            ("source", "eq.inline"), ("excluded_reason", "is.null"), ("storage_path", "not.is.null"),
            ("created_at", f"gte.{start.astimezone(timezone.utc).isoformat()}"),
            ("created_at", f"lt.{end.astimezone(timezone.utc).isoformat()}"),
            ("order", "created_at")])
        page = http("GET", f"{url}/rest/v1/vision_band_estimates?{q}", {**auth, "Range": f"{offset}-{offset + 999}"})
        rows += page
        if len(page) < 1000:
            break
        offset += 1000
    # Each reading has a row per prompt; the deciding row carries the instruction.
    readings = {}
    for r in rows:
        if r["lot_number_text"] not in readings or r["operator_instruction"]:
            readings[r["lot_number_text"]] = r

    folder.mkdir(parents=True, exist_ok=True)

    def fetch(r):
        dest = folder / f"{r['lot_number_text']}.jpg"
        if not (dest.exists() and dest.read_bytes()[-2:] == b"\xff\xd9"):
            try:
                dest.write_bytes(http("GET", f"{url}/storage/v1/object/{BUCKET}/{r['storage_path']}", auth, raw=True))
            except urllib.error.HTTPError:
                return None
        return {**r, "file": dest.name}
    with ThreadPoolExecutor(8) as pool:
        manifest = [m for m in pool.map(fetch, readings.values()) if m]
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return len(manifest)


def run(*args):
    subprocess.run([sys.executable, *map(str, args)], check=True, cwd=HERE)


def ls_up():
    try:
        http("GET", f"{LS_URL}/health")
        return True
    except Exception:
        return False


def queue():
    live = json.loads((HERE.parents[1] / "rig" / "inline" / "models" / "meo.json")
                      .read_text(encoding="utf-8-sig"))["version"]
    run("tile_amas.py")
    run("sync_amas.py")
    # --force: the new tiles are few, too few for prelabel's boxes-per-tile check.
    run("prelabel_amas.py", "--name", live, "--new-only", "--force")
    run("reorder_amas.py")
    PENDING.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, help="only the last N days")
    ap.add_argument("--queue-only", action="store_true")
    args = ap.parse_args()

    if not args.queue_only:
        first = datetime.fromisoformat(CURRENT_LOOK.replace("Z", "+00:00")).astimezone(TZ).date()
        yesterday = datetime.now(TZ).date() - timedelta(days=1)
        if args.days:
            first = max(first, yesterday - timedelta(days=args.days - 1))
        day = first
        while day <= yesterday:
            folder = ROOT / f"cycle_{day:%m%d}"
            if not (folder / "plastic_screen.json").exists():
                n = pull_day(day, folder)
                print(f"{day}: {n} photos", flush=True)
                if n:
                    run(SCREEN, folder, "--top", "10")
                    before = len(json.loads((AMAS / "amas_photos.json").read_text(encoding="utf-8")))
                    run("add_plastic_photos.py", folder)
                    after = len(json.loads((AMAS / "amas_photos.json").read_text(encoding="utf-8")))
                    if after > before:
                        PENDING.touch()
                    for f in folder.glob("*.jpg"):
                        f.unlink()
            day += timedelta(days=1)

    if not PENDING.exists():
        print("Nothing new to queue.")
    elif ls_up():
        queue()
    else:
        print("Label Studio is not running: the new plastic tiles are queued the next time start_meo.ps1 runs.")


if __name__ == "__main__":
    main()
