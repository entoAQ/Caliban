#!/usr/bin/env python3
"""Flash-lit capture for the inline rig.

The camera (Camera Module 3) has a rolling shutter: rows start and stop
exposing one after another. A flash lasts ~30 us, so it lights only the rows
exposing at that instant. Fire it while *every* row is exposing and the frame
is lit evenly; fire it a moment early or late and part of the frame is dark.

The exposure therefore has to be longer than the readout -- but not much
longer, because the chute is never fully dark. Room light is recorded for the
whole exposure while the product moves, and lands on the photo as a smear
over the flash-frozen image. So the rig uses the sensor's fast mode, a
1536x864 binned centre crop read out in ~7.5 ms, with a 15 ms exposure:
a ~7 ms window in which every row is exposing, and a quarter of the room
light a 60 ms exposure collected.

Where the window sits was measured, not assumed (bench, 2026-10-05). The
SensorTimestamp libcamera reports for a frame is when its first row stops
exposing. Swept in 1 ms steps, a flash 3-7 ms before that timestamp lit the
frame evenly; 8 ms just short of it, 10-14 ms lit a shrinking top part --
exactly a 7.5 ms readout. Frames come exactly PERIOD apart, so the next
frames' timestamps can be predicted and the flash fired FIRE_BEFORE_MS
ahead of one, in the middle of the window.

Every capture is checked before it is used: lit at all (the flash fired), and
lit evenly (the timing held). A failed check is retried, then reported -- the
loop turns that into a flash fault on the screen rather than sending Caliban a
dark or half-lit photo to judge.

Settings live in ~/inline_camera.json so a calibration can change them without
touching the code; anything missing takes the defaults below.

    python3 flashcam.py                 # one test capture -> ~/captures/inline/TEST.jpg
    python3 flashcam.py wb              # white balance under the flash, card in the centre
    python3 flashcam.py wb 0.3,0.3,0.7,0.7   # ... or on a region (fractions x0,y0,x1,y1)
    python3 flashcam.py focus           # sweep the lens under the flash, keep the sharpest
    python3 flashcam.py focus-shots     # centre crops at a few lens positions, to compare by eye
    python3 flashcam.py focus-live [s]  # HQ camera: a flash photo every s (30) + crispness at http://<pi>:8000/
    python3 flashcam.py sweep           # measure the firing window for this camera and save it
    python3 flashcam.py daylight        # colour from the camera's own calibration at flash colour
    python3 flashcam.py reference       # flash photo of the EMPTY chute, for the product check
    python3 flashcam.py reference --force   # the same, even with product in view
    python3 flashcam.py motion          # line-running scores, to set motion_threshold
"""

import gc
import json
import os
import time

HOME = os.path.expanduser("~")
SETTINGS_FILE = os.path.join(HOME, "inline_camera.json")

# Per camera, by sensor. Each is the camera's fast mode: a short readout lets
# the exposure stay short, which keeps room-light smear down. fire_before_ms
# is where the flash lands in the all-rows window; `flashcam.py sweep`
# measures it and saves the middle of the window to the settings file.
CAMERA_DEFAULTS = {
    # Camera Module 3 (any variant). 1536x864 binned centre crop, ~7.5 ms
    # readout; 15 ms exposure gives a ~7 ms window, measured 2026-10-05.
    "imx708": {
        "size": [1536, 864], "sensor_size": [1536, 864],
        "exposure_us": 15000, "period_us": 25000, "fire_before_ms": 3.5,
        "colour_gains": [1.8, 1.6],
        "lens_position": 2.8,      # dioptres = 1 / metres; set by `focus`
    },
    # HQ Camera. 1332x990 binned crop (the 120 fps mode), readout under
    # ~8.3 ms. Timing not yet measured on this camera: run `sweep`.
    # No focus motor -- focus is the lens ring, set by hand.
    "imx477": {
        "size": [1332, 990], "sensor_size": [1332, 990],
        "exposure_us": 15000, "period_us": 25000, "fire_before_ms": 3.5,
        "colour_gains": [2.0, 1.8],
    },
}

DEFAULTS = {
    "analogue_gain": 1.0,
    "flash_gpio": 17,
    # How long the trigger is held closed. The flash fires as it closes, so
    # this does not move the moment of firing -- it only gives a marginal
    # closure longer to register. 3 ms missed intermittently on the bench
    # (2026-10-06) where 20 ms did not.
    "pulse_ms": 20,
    # After a miss, wait this long and fire again, up to `attempts` in all.
    # On the bench (2026-10-06, transistor trigger) about 1 shot in 11 missed
    # at random, and 10 s gave AA cells time to recover. On mains at 1/128
    # that is far more than the flash needs (the calibration tools retry
    # after 1.5 s), and at a photo every 15 s a 10 s wait pushed the reading
    # past its slot: on 2026-11-10 about 1 photo in 9 needed a retry, every one
    # of them "no flash" with the trigger on time. 2 s keeps a retried reading
    # inside its slot; whether a retry 2 s on lands as often as one 10 s on
    # shows in the tally (loop.count_flash: retries, misses by kind).
    "recharge_s": 2.0,
    "attempts": 6,
    # Acceptance: a frame is "flash-lit" when its mean is this much above the
    # frame taken without flash, and "whole" when every one of `bands`
    # horizontal strips got at least `band_min_share` of the best-lit strip's
    # flash. A timing miss leaves strips at room-light level (share ~0); the
    # flash sitting nearer one end of the view only makes a smooth gradient
    # (~0.8 measured 2026-10-06), which must pass. An earlier top-vs-bottom
    # ratio of 0.8 failed exactly that gradient, six times in a row.
    "min_flash_gain": 20.0,
    "bands": 8,
    "band_min_share": 0.35,
    # Is the line running? Without the flash: a few long, sensitive exposures
    # in the little room light under the tote, a fraction of a second apart.
    # Moving product changes between them; an empty or stopped chute does
    # not. The score is the mean frame-to-frame change (0-255) on 8x8-pixel
    # blocks, which averages the sensor noise of a high gain away.
    # motion_threshold is set by calibration (`flashcam.py motion`, line
    # running and line stopped); the default is a guess until then.
    "motion_exposure_us": 100000,
    "motion_gain": 8.0,
    "motion_frames": 4,
    "motion_gap_s": 0.3,
    "motion_threshold": 3.0,
    "motion_min_brightness": 4.0,   # darker than this, there is nothing to judge by
    # Is there product in the photo? Compared tile by tile with a flash photo
    # of the empty chute (`flashcam.py reference`): a tile counts as product
    # when its colour differs from the empty chute's by more than
    # coverage_diff (0-255). Below min_coverage the photo is not analysed.
    "coverage_grid": [32, 24],
    "coverage_diff": 25.0,
    "min_coverage": 0.30,
    # How much product is in the photo, pixel by pixel (product_share): the
    # flow, for sizing a burst. Crop as the chute prompts' (top, left share).
    "product_crop": [0.22, 0.10],
    "product_min_sat": 0.28,
    # Below this product share a photo is not analysed, whatever the tile
    # coverage says. The detector's ME% divides by product pixels, so an
    # empty chute with one false box reads thousands of percent (3909 % on
    # 2026-10-23, 39 product px, after the flash was moved and the reference
    # no longer matched). Running flow measures 0.25-0.40.
    "min_product": 0.02,
    # Record everything (Tim, 2026-11-21): a photo every interval whatever
    # the motion check says, and the photos with too little product (or
    # taken while the line looks stopped) recorded too -- photo, detector
    # pixels, product share -- but with no instruction and outside every
    # decision and lot estimate (operator_instruction null). Whatever falls
    # down the chute goes to the bag, so its make-up matters even when the
    # stream is thin. Off unless ~/inline_camera.json says true.
    "record_all": False,
    # During a stop, fire the flash this often anyway: the TT520III falls
    # into a sleep only its button wakes after ~10 min without a trigger.
    "keepalive_s": 480,
    # Flash strength against the reference photo, measured on the tiles that
    # still look like bare chute. Bare chute is picked by colour -- each
    # tile's r:g:b proportions within this distance of the reference's --
    # because brightness is exactly what a tiring flash changes.
    # Only judged when most of the view is bare (flash_min_tiles): grey frass
    # and dust on a running chute pass the colour test but are darker than
    # the clean chute, and read as a failing flash -- 0.90 to 0.62 in ten
    # minutes of running product on 2026-10-13. Mostly-bare views are the
    # keep-alive photos during stops and sparse moments, which is enough.
    "flash_chroma_tol": 0.03,
    "flash_min_tiles": 0.60,
    # The camera mounted upside down (the box rebuilt on 2026-10-24 fits its
    # cables that way): turn every accepted photo half a turn, so the crop,
    # the reference and the detector see the chute the way round they were
    # set up on. Set in ~/inline_camera.json; the flash check before it works
    # on the sensor's own rows and is unaffected.
    "rotate_180": False,
    # Raw cut-outs of the bright spots, for plastic (2026-11-10). White
    # plastic, wheat and larva gloss all clip to the same white in the JPEG:
    # the colour gains and the tone curve push them past 255 even where the
    # sensor itself is not full. The raw frame has 10-12 bits, so a spot that
    # is 255 in the JPEG may still carry its colour there. With raw_crops on,
    # every accepted photo saves up to raw_crops_max small raw cut-outs (and
    # the same cut-out of the photo) around clipped spots that stand out from
    # darker surroundings -- pieces, not bare-chute glare -- to
    # RAW_CROP_DIR/<photo>.npz, for training/amas/raw_headroom.py. Off by
    # default: switch on in ~/inline_camera.json. Stops saving past
    # raw_crops_max_mb on disk. Keep-alive photos are skipped.
    "raw_crops": False,
    # 16 a photo, 32 px: all 14 known plastic pieces of 2026-10-26..11-08
    # caught (8 a photo caught 8 -- gloss on larvae takes the places);
    # ~12 a production photo, ~40 KB, a few hundred MB a day.
    "raw_crops_max": 16,
    # Areas never cut out, as (x0, y0, x1, y1) fractions of the saved photo:
    # outside the analysed crop (product_crop) and the steel bar top right --
    # the same as training/labelstudio/screen_plastic.py drops.
    "raw_crop_skip": [[0, 0, 1, 0.22], [0, 0, 0.10, 1], [0.826, 0, 1, 0.303]],
    "raw_crop_px": 32,
    "raw_crops_max_mb": 2000,
}

RAW_CROP_DIR = os.path.join(HOME, "captures", "raw_crops")
_raw_modes = {}   # sensor size -> picamera2 sensor mode, for the raw stream

REFERENCE_FILE = os.path.join(HOME, "inline_reference.npy")


class FlashNotFired(Exception):
    """No flash in the frame after every attempt: flash off, asleep, batteries
    flat, or the trigger wiring has come loose. .missed as in capture()."""
    missed = None


class FlashTiming(Exception):
    """The flash fired but kept landing outside the all-rows window.
    .missed as in capture()."""
    missed = None


def camera_family():
    """'imx708', 'imx477', ... for the camera plugged in, without opening it.
    Variants share their family's settings (imx708_wide_noir -> imx708)."""
    try:
        from picamera2 import Picamera2
        model = (Picamera2.global_camera_info() or [{}])[0].get("Model", "")
    except Exception:
        model = ""
    for family in CAMERA_DEFAULTS:
        if model.startswith(family):
            return family
    return "imx708"


def load_settings():
    """Common defaults, then the fitted camera's, then ~/inline_camera.json.

    The file holds what calibration measured *for one camera* -- delete it
    when the camera is swapped, or the old camera's focus and colour carry
    over to the new one."""
    settings = dict(DEFAULTS)
    settings["camera"] = camera_family()
    settings.update(CAMERA_DEFAULTS.get(settings["camera"], {}))
    try:
        with open(SETTINGS_FILE) as f:
            settings.update(json.load(f))
    except FileNotFoundError:
        pass
    return settings


def _boottime_ns():
    # SensorTimestamp is CLOCK_BOOTTIME; compare like with like.
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _brightness(array):
    """(mean, top-quarter mean, bottom-quarter mean) on a coarse grid."""
    g = array[::16, ::16].mean(axis=2)
    q = g.shape[0] // 4
    return float(g.mean()), float(g[:q].mean()), float(g[-q:].mean())


def _bands(array, n):
    """Mean brightness of n horizontal strips, top to bottom. Rows are what a
    rolling shutter exposes one after another, so a flash that missed part of
    the exposure shows up as whole strips left dark."""
    g = array[::8, ::8].mean(axis=2)
    edges = [round(i * g.shape[0] / n) for i in range(n + 1)]
    return [float(g[edges[i]:edges[i + 1]].mean()) for i in range(n)]


def _tiles(array, grid):
    """Mean colour of each tile on a cols x rows grid -> (rows, cols, 3)."""
    cols, rows = grid
    h, w = array.shape[:2]
    a = array[:h - h % rows, :w - w % cols].astype(float)
    return a.reshape(rows, a.shape[0] // rows, cols, a.shape[1] // cols, 3).mean(axis=(1, 3))


_reference = {}


def coverage(array, settings):
    """Share of the view that is not empty chute (0-1), or None without a
    reference photo of the empty chute or when it was taken in another mode."""
    import numpy as np
    try:
        mtime = os.path.getmtime(REFERENCE_FILE)
    except OSError:
        return None
    if _reference.get("mtime") != mtime:
        _reference.update(mtime=mtime, tiles=np.load(REFERENCE_FILE))
    ref = _reference["tiles"]
    tiles = _tiles(array, settings["coverage_grid"])
    if tiles.shape != ref.shape:
        return None
    # Corrected for the flash's strength first: as the batteries tire, bare
    # chute darkens away from the reference and would otherwise count as
    # product -- an empty chute read 100 % covered at 70 % flash in testing.
    level = flash_level(array, settings)
    if level:
        tiles = tiles / level
    diff = np.abs(tiles - ref).mean(axis=2)
    return round(float((diff > settings["coverage_diff"]).mean()), 3)


def product_share(array, settings):
    """Share of the analysed view (0-1) that is product -- larvae and frass --
    pixel by pixel: warm, saturated colour, where the chute and the shadows
    are grey to blue. Over the same crop the chute prompts look at. It
    measures the flow: coverage() works on ~6 mm tiles, and at normal flow
    almost every tile is touched by a larva or its shadow (0.93 on every photo,
    2026-10-17), while this tracked the model's own larva count at r = 0.95 and
    ran 0.02 to 0.44 per photo the same afternoon. No reference needed."""
    import numpy as np
    top, left = settings["product_crop"]
    h, w = array.shape[:2]
    a = array[int(h * top)::4, int(w * left)::4, ::-1].astype(np.float32)   # BGR -> RGB
    mx, mn = a.max(axis=2), a.min(axis=2)
    sat = (mx - mn) / np.maximum(mx, 1)
    prod = (sat > settings["product_min_sat"]) & (a[..., 0] > a[..., 2] + 15) & (mx > 50)
    return round(float(prod.mean()), 3)


def flash_level(array, settings):
    """Flash strength relative to the empty-chute reference: ~1.0 when as
    bright as then, lower as the batteries tire. None without a reference or
    without enough bare chute in view to judge by."""
    import numpy as np
    try:
        mtime = os.path.getmtime(REFERENCE_FILE)
    except OSError:
        return None
    if _reference.get("mtime") != mtime:
        _reference.update(mtime=mtime, tiles=np.load(REFERENCE_FILE))
    ref = _reference["tiles"]
    tiles = _tiles(array, settings["coverage_grid"])
    if tiles.shape != ref.shape:
        return None
    lum, ref_lum = tiles.mean(axis=2), ref.mean(axis=2)
    chroma = tiles / np.maximum(tiles.sum(axis=2, keepdims=True), 1)
    ref_chroma = ref / np.maximum(ref.sum(axis=2, keepdims=True), 1)
    bare = (np.abs(chroma - ref_chroma).max(axis=2) < settings["flash_chroma_tol"]) & (ref_lum > 10)
    if bare.mean() < settings["flash_min_tiles"]:
        return None
    return round(float(np.median(lum[bare] / ref_lum[bare])), 3)


def save_reference(force=False):
    """Flash photo of the EMPTY chute, kept as what "no product" looks like,
    and the destoner's lip fitted on it (meo_detect.save_view). Take it with
    the line stopped and the chute clear; redo it if the camera, the flash,
    the aperture or the chute surface changes. Refused, the old reference and
    view kept, when the photo shows product (over min_product, as a reading
    would skip it), unless force. Returns {"ok", "share", "lip", "why",
    "photo"}; also run from the doctor's "Nouvelle référence" button."""
    import numpy as np
    s = load_settings()
    keep = {}
    photo = os.path.join(HOME, "captures", "inline", "REFERENCE.jpg")
    trial = os.path.join(HOME, "captures", "inline", "REFERENCE-try.jpg")
    m = capture(trial, s, keep=keep)
    share = round(float(product_share(keep["array"], s)), 3)
    if share > s["min_product"] and not force:
        print(f"refused: {share:.1%} of the view is product (empty chute under "
              f"{s['min_product']:.0%}); the previous reference is kept. Photo: {trial}")
        return {"ok": False, "why": "product", "share": share, "photo": trial}
    os.replace(trial, photo)
    np.save(REFERENCE_FILE, _tiles(keep["array"], s["coverage_grid"]))
    print(f"reference saved to {REFERENCE_FILE} (mean {m['mean']:.0f}, product {share:.1%}); "
          f"photo in ~/captures/inline/REFERENCE.jpg")
    out = {"ok": True, "share": share, "lip": None, "photo": photo}
    # The destoner's lip on the same empty chute, whole: the detector leaves
    # it out of the full-frame numbers, and the doctor's view check watches
    # for it moving.
    try:
        import meo_detect
        view = meo_detect.save_view(photo)
    except Exception as e:
        print(f"lip not fitted ({type(e).__name__}: {e}); the previous view is kept")
        out["why"] = "lip_error"
        return out
    if view is None:
        print("no lip found on the reference photo; the previous view is kept "
              f"({meo_detect.load_view().get('source') or 'none'})")
        out["why"] = "no_lip"
    else:
        lip = view["lip"]
        out["lip"] = {"angle": lip["angle"], "share": lip["share"]}
        print(f"lip fitted: {lip['angle']} deg, {100 * lip['share']:.1f}% of the frame, "
              f"saved to {meo_detect.VIEW_FILE} -- the doctor's view check starts from it")
    return out


def _blocks(gray, n=8):
    h, w = gray.shape
    return gray[:h - h % n, :w - w % n].reshape(h // n, n, w // n, n).mean(axis=(1, 3))


def motion_check(settings=None):
    """Is product moving under the camera? No flash.

    Returns {"score", "brightness", "running"}; running is None when it is
    too dark to tell (lights out, cover sealed) -- the caller decides what an
    unknown means. Opens and closes the camera like capture()."""
    import numpy as np
    from picamera2 import Picamera2
    s = settings or load_settings()
    cam = Picamera2()
    try:
        frame_us = s["motion_exposure_us"] + 20000
        cam.configure(cam.create_still_configuration(
            main={"size": tuple(s["size"]), "format": "RGB888"},
            **({"sensor": {"output_size": tuple(s["sensor_size"])}} if s.get("sensor_size") else {}),
            buffer_count=2,
            controls={"ExposureTime": s["motion_exposure_us"], "AnalogueGain": s["motion_gain"],
                      "AeEnable": False, "AwbEnable": False, "ColourGains": tuple(s["colour_gains"]),
                      "FrameDurationLimits": (frame_us, frame_us)}))
        cam.start()
        time.sleep(0.5)
        frames = []
        for _ in range(s["motion_frames"]):
            frames.append(_blocks(cam.capture_array("main").astype(float).mean(axis=2)))
            time.sleep(s["motion_gap_s"])
    finally:
        try:
            cam.stop()
        finally:
            cam.close()
    brightness = float(np.mean(frames))
    score = float(np.mean([np.abs(b - a).mean() for a, b in zip(frames, frames[1:])]))
    running = None if brightness < s["motion_min_brightness"] else score >= s["motion_threshold"]
    return {"score": round(score, 2), "brightness": round(brightness, 1), "running": running}


def keepalive(settings=None):
    """Fire the flash once with no photo, so it does not fall asleep."""
    from gpiozero import DigitalOutputDevice
    s = settings or load_settings()
    flash = DigitalOutputDevice(s["flash_gpio"])
    try:
        flash.on()
        time.sleep(s["pulse_ms"] / 1000)
        flash.off()
    finally:
        flash.close()


def _dir_mb(d):
    try:
        return sum(e.stat().st_size for e in os.scandir(d) if e.is_file()) / 1e6
    except FileNotFoundError:
        return 0.0


def bright_spots(array, n, skip=(), rotated=False, cell=8, min_px=6, around_max=200):
    """Up to n (x, y) centres, in `array`'s pixels, of clipped spots that
    stand out from darker surroundings: the cells of `cell` px with the most
    clipped whitish pixels (some channel at 250 or more, none under 200 --
    white plastic clips in red and green while blue stays near 240, the
    colour gains being 2.0 and 1.8), where the 5x5 cells around average under
    `around_max` -- a piece or a husk on chute or among larvae, not the bare
    chute clipping on an over-bright photo. `skip`: areas left out, as
    fractions of the saved photo, i.e. turned half a turn when `rotated`.
    Numpy only (no OpenCV on the Pi). Spots at least 6 cells apart."""
    import numpy as np
    h, w = array.shape[0] // cell * cell, array.shape[1] // cell * cell
    a = array[:h, :w]
    white = (a.max(axis=2) >= 250) & (a.min(axis=2) >= 200)
    for x0, y0, x1, y1 in skip:
        if rotated:
            x0, y0, x1, y1 = 1 - x1, 1 - y1, 1 - x0, 1 - y0
        white[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)] = False
    count = white.reshape(h // cell, cell, w // cell, cell).sum(axis=(1, 3))
    grey = a.mean(axis=2).reshape(h // cell, cell, w // cell, cell).mean(axis=(1, 3))
    pad = np.pad(grey, 2, mode="edge")
    around = sum(pad[i:i + grey.shape[0], j:j + grey.shape[1]] for i in range(5) for j in range(5)) / 25
    # Gloss on a pale larva is faintly yellow where it clips (saturation 45+
    # of 255), white plastic is not (36 and below; screen_plastic.GLOSS_S):
    # whitish spots first, gloss only in the places left over.
    sat = (a.max(axis=2).astype(np.int32) - a.min(axis=2)) * 255 // np.maximum(a.max(axis=2), 1)
    sat_sum = np.where(white, sat, 0).reshape(h // cell, cell, w // cell, cell).sum(axis=(1, 3))
    whitish = sat_sum < 44 * np.maximum(count, 1)
    score = np.where((count >= min_px) & (around < around_max), count + 10000 * whitish, 0)
    spots = []
    for k in np.argsort(score, axis=None)[::-1]:
        cy, cx = divmod(int(k), score.shape[1])
        if score[cy, cx] == 0 or len(spots) >= n:
            break
        if all(abs(cy - y) >= 6 or abs(cx - x) >= 6 for y, x in spots):
            spots.append((cy, cx))
    return [(x * cell + cell // 2, y * cell + cell // 2) for y, x in spots]


def _save_raw_crops(path, array, raw, meta, bits, fmt, s, log):
    """Save raw and processed cut-outs around the photo's bright spots to
    RAW_CROP_DIR/<photo>.npz (see DEFAULTS raw_crops). `array` and `raw` are
    the same frame, both in the sensor's orientation."""
    import numpy as np
    if _dir_mb(RAW_CROP_DIR) > s["raw_crops_max_mb"]:
        return
    spots = bright_spots(array, s["raw_crops_max"], s.get("raw_crop_skip", ()), bool(s.get("rotate_180")))
    if not spots:
        return
    h, w = array.shape[:2]
    # Unpacked raw comes as bytes, two to a pixel, rows padded to a stride.
    if raw.dtype == np.uint8:
        raw = raw.view("<u2")
    raw = raw[:h, :w]
    half = s["raw_crop_px"] // 2
    raws, rgbs, boxes = [], [], []
    for x, y in spots:
        # Even corner: the cut-out keeps the sensor's colour-filter pattern.
        x0 = min(max(0, x - half), w - 2 * half) // 2 * 2
        y0 = min(max(0, y - half), h - 2 * half) // 2 * 2
        raws.append(raw[y0:y0 + 2 * half, x0:x0 + 2 * half].copy())
        rgbs.append(array[y0:y0 + 2 * half, x0:x0 + 2 * half, ::-1].copy())   # BGR -> RGB
        boxes.append((x0, y0, 2 * half, 2 * half))
    os.makedirs(RAW_CROP_DIR, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    np.savez_compressed(
        os.path.join(RAW_CROP_DIR, stem + ".npz"),
        raw=np.stack(raws), rgb=np.stack(rgbs), boxes=np.array(boxes),
        frame=np.array([w, h]), rotate_180=bool(s.get("rotate_180")),
        bits=np.array(bits or 0), fmt=fmt,   # e.g. SRGGB10: the colour-filter order and depth
        meta=json.dumps({k: meta.get(k) for k in ("SensorBlackLevels", "ColourGains", "ColourCorrectionMatrix",
                                                  "ExposureTime", "AnalogueGain", "DigitalGain",
                                                  "SensorTimestamp")}, default=str))


def capture(path, settings=None, log=print, keep=None):
    """Take one flash-lit photo to `path` (JPEG). Returns a dict of what was
    measured, for the loop to keep and the screen's health chips to use.

    The camera is opened for each capture and closed after, rather than held
    open between readings five minutes apart: it frees it for preview.py and
    calibration in between, and a camera that wedges cannot outlive one capture.

    keep: a dict to receive the accepted frame as keep["array"] (BGR, as
    picamera2 delivers "RGB888"), for calibration to measure.
    """
    from gpiozero import DigitalOutputDevice
    from picamera2 import Picamera2
    from libcamera import controls as lc
    from PIL import Image

    s = settings or load_settings()
    period_ns = s["period_us"] * 1000
    flash = DigitalOutputDevice(s["flash_gpio"])
    cam = Picamera2()
    want_raw = bool(s.get("raw_crops")) and not os.path.basename(path).startswith("KEEPALIVE")
    raw_stream = {}
    if want_raw:
        try:
            # The sensor mode the main stream uses, unpacked (16 bits a pixel,
            # no compression) so the cut-outs are plain numbers.
            size = tuple(s.get("sensor_size") or s["size"])
            # Listing the modes reconfigures the camera once per mode (a second
            # or two): done once per process, not at every capture.
            if size not in _raw_modes:
                _raw_modes[size] = next(m for m in cam.sensor_modes if tuple(m["size"]) == size)
            mode = _raw_modes[size]
            raw_stream = {"raw": {"format": mode["unpacked"], "size": size}}
            raw_bits, raw_fmt = mode.get("bit_depth"), mode["unpacked"]
        except Exception as e:
            log(f"raw crops off for this capture: no raw stream ({e})")
            want_raw = False
    try:
        config = cam.create_still_configuration(
            main={"size": tuple(s["size"]), "format": "RGB888"},
            **raw_stream,
            **({"sensor": {"output_size": tuple(s["sensor_size"])}} if s.get("sensor_size") else {}),
            buffer_count=4,
            controls={
                "ExposureTime": s["exposure_us"],
                "AnalogueGain": s["analogue_gain"],
                "AeEnable": False,
                "AwbEnable": False,
                "ColourGains": tuple(s["colour_gains"]),
                "FrameDurationLimits": (s["period_us"], s["period_us"]),
                # Only on a camera with a focus motor; the HQ camera has none
                # and would refuse the controls.
                **({"AfMode": lc.AfModeEnum.Manual, "LensPosition": s["lens_position"]}
                   if "LensPosition" in cam.camera_controls and "lens_position" in s else {}),
            },
        )
        cam.configure(config)
        cam.start()
        time.sleep(1.0)          # controls settle; the first frames are not trusted

        r = cam.capture_request()
        dark = r.make_array("main")
        r.release()
        ambient = _brightness(dark)[0]
        amb_bands = _bands(dark, s["bands"])

        fired_any = False
        # Attempts that gave no photo, by why: "no_flash" (no light at all:
        # the flash did not fire) or "split" (it fired, but not across the
        # whole frame: the timing).
        missed = {"no_flash": 0, "split": 0}
        for attempt in range(1, s["attempts"] + 1):
            r = cam.capture_request()
            ts = r.get_metadata()["SensorTimestamp"]
            r.release()
            # Aim at the first frame whose firing moment is still comfortably
            # ahead. Counted from now, not from "two frames after this one":
            # a request that was waiting in the queue carries a timestamp from
            # the past, and aiming relative to it would aim at a frame that has
            # already gone by.
            lead_ns = int(s["fire_before_ms"] * 1_000_000)
            margin_ns = 5_000_000
            frames_ahead = -(-(_boottime_ns() + margin_ns + lead_ns - ts) // period_ns)
            target_ts = ts + max(1, frames_ahead) * period_ns
            fire_at = target_ts - lead_ns
            # The window is ~7 ms wide and aimed at its middle, so a pause of
            # more than ~3.5 ms between the wait ending and the flash firing
            # misses it -- seen on 2026-10-06, the flash visibly firing outside
            # the exposure. Python's garbage collector is the classic source of
            # such a pause, so it is held off for these few milliseconds; the
            # scheduler is the other, which caliban-inline.service handles by
            # running the loop at real-time priority.
            gc.disable()
            try:
                while _boottime_ns() < fire_at:
                    pass             # busy-wait: sleep() is far too coarse for this
                flash.on()
                fired_at = _boottime_ns()
            finally:
                gc.enable()
            time.sleep(s["pulse_ms"] / 1000)
            flash.off()
            late_ms = (fired_at - fire_at) / 1e6

            while True:
                r = cam.capture_request()
                if r.get_metadata()["SensorTimestamp"] >= target_ts - period_ns // 2:
                    array = r.make_array("main")
                    if want_raw:
                        raw, raw_meta = r.make_array("raw"), r.get_metadata()
                    r.release()
                    break
                r.release()

            mean, top, bottom = _brightness(array)
            lit = mean - ambient >= s["min_flash_gain"]
            # The flash's own share in each strip, room light taken off: the
            # light under the tote is not even (brighter where the chute comes
            # in), and left in it would make a half-lit frame look whole.
            shares = [b - a for b, a in zip(_bands(array, s["bands"]), amb_bands)]
            even = lit and min(shares) >= s["band_min_share"] * max(shares)
            fired_any |= lit
            if even:
                if want_raw:
                    # Before the half turn: the raw frame is in the sensor's
                    # own orientation, and so is `array` until then.
                    try:
                        _save_raw_crops(path, array, raw, raw_meta, raw_bits, raw_fmt, s, log)
                    except Exception as e:
                        log(f"raw crops not saved: {e}")
                if s.get("rotate_180"):
                    array = array[::-1, ::-1].copy()
                    top, bottom = bottom, top
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                Image.fromarray(array[..., ::-1]).save(path, quality=92)
                if keep is not None:
                    keep["array"] = array
                coarse = array[::8, ::8]
                return {"mean": round(mean, 1), "top": round(top, 1), "bottom": round(bottom, 1),
                        "ambient": round(ambient, 1), "attempts": attempt, "missed": missed,
                        "late_ms": round(late_ms, 2),
                        # Share of the frame blown out in some channel: detail
                        # there is gone, and pale frass on pale larvae is the
                        # first thing lost. Aim well under a few percent.
                        "clipped_pct": round(float((coarse >= 250).any(axis=2).mean()) * 100, 1),
                        # Share of the view that is not empty chute, when a
                        # reference exists; the loop skips sending below
                        # min_coverage.
                        "coverage": coverage(array, s),
                        # Share of the analysed view that is product: the flow.
                        "product": product_share(array, s),
                        # Flash strength against the reference: ~1.0 healthy,
                        # falling as the batteries tire.
                        "flash_level": flash_level(array, s),
                        # The share of the photo that is room light, i.e. smear.
                        "ambient_share": round(ambient / mean, 2) if mean else None}
            # How late the trigger went out, against a margin of ~3.5 ms: a
            # large number here means the Pi was busy, not that the flash failed.
            log(f"flash attempt {attempt}: mean {mean:.0f} (ambient {ambient:.0f}) "
                f"strips {' '.join(f'{v:.0f}' for v in shares)} fired {late_ms:+.2f} ms late "
                f"-> {'split' if lit else 'no flash'}")
            missed["split" if lit else "no_flash"] += 1
            time.sleep(s["recharge_s"])

        if fired_any:
            e = FlashTiming(f"flash landed outside the exposure window {s['attempts']} times")
        else:
            e = FlashNotFired(f"no flash in {s['attempts']} attempts (ambient {ambient:.0f})")
        e.missed = missed
        raise e
    finally:
        try:
            cam.stop()
        finally:
            cam.close()
            flash.close()


def _save_setting(key, value):
    current = {}
    try:
        with open(SETTINGS_FILE) as f:
            current = json.load(f)
    except FileNotFoundError:
        pass
    current[key] = value
    with open(SETTINGS_FILE, "w") as f:
        json.dump(current, f, indent=1)


def _sharpness(array, region=(0.25, 0.25, 0.75, 0.75)):
    """Variance of a Laplacian over the middle of the frame: high when edges
    are crisp, low when blurred. Only comparable between photos of the same
    scene, which is all a focus sweep needs."""
    import numpy as np
    h, w = array.shape[:2]
    x0, y0, x1, y1 = region
    g = array[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)].mean(axis=2)
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(np.var(lap))


def focus(near=0.5, far=8.0):
    """Find the lens position that makes the scene sharpest, under the flash,
    and save it as lens_position.

    Autofocus is off for readings so every photo is focused the same; this
    is how that fixed position is chosen. A sweep under the flash rather than
    the camera's own autofocus: the tote is too dark for autofocus, and this
    measures the photos exactly as readings will be taken. Put product (or
    anything with fine detail) under the camera at the height the stream will
    be, first. Positions are dioptres, 1 / distance in metres.
    """
    s = load_settings()
    base = dict(s, attempts=3, recharge_s=1.5)
    path = os.path.join(HOME, "captures", "inline", "FOCUS.jpg")

    def measure(pos):
        keep = {}
        capture(path, dict(base, lens_position=pos), log=lambda *_: None, keep=keep)
        v = _sharpness(keep["array"])
        print(f"  lens {pos:5.2f} dioptres (~{100 / pos:4.0f} cm): sharpness {v:8.1f}", flush=True)
        return v

    print("coarse sweep", flush=True)
    step = 0.5
    coarse = {p: measure(p) for p in [round(near + i * step, 2) for i in range(int((far - near) / step) + 1)]}
    best = max(coarse, key=coarse.get)
    print(f"fine sweep around {best}", flush=True)
    around = [round(best + d, 2) for d in (-0.4, -0.3, -0.2, -0.1, 0.1, 0.2, 0.3, 0.4) if near <= best + d <= far]
    fine = {p: measure(p) for p in around}
    fine[best] = coarse[best]
    best = max(fine, key=fine.get)
    _save_setting("lens_position", best)
    print(f"saved lens_position {best} (~{100 / best:.0f} cm) to {SETTINGS_FILE}")


def focus_shots(positions=(0.0, 2.0, 3.5, 5.0, 8.0)):
    """Save a 100% crop of the middle of a flash photo at each lens position,
    for comparing by eye -- the arbiter when the sharpness score is in doubt
    (2026-10-06: the score barely moved across the whole lens range although
    the camera reported the lens moving)."""
    from PIL import Image
    s = load_settings()
    out_dir = os.path.join(HOME, "captures", "inline", "focus")
    os.makedirs(out_dir, exist_ok=True)
    for pos in positions:
        keep = {}
        capture(os.path.join(out_dir, "full.jpg"), dict(s, lens_position=pos, attempts=3, recharge_s=1.5),
                log=lambda *_: None, keep=keep)
        a = keep["array"]
        h, w = a.shape[:2]
        crop = a[h // 2 - 200:h // 2 + 200, w // 2 - 300:w // 2 + 300, ::-1]
        name = os.path.join(out_dir, f"lens_{pos:04.1f}.png")
        Image.fromarray(crop).save(name)
        print(f"lens {pos:4.1f} dioptres (~{100 / pos if pos else float('inf'):.0f} cm): "
              f"sharpness {_sharpness(a):7.1f} -> {name}", flush=True)
    print(f"compare the crops in {out_dir} at 100% zoom")


def _edge_crispness(array, region=(0.10, 0.22, 1.0, 1.0)):
    """Fine-scale edge energy over coarse-scale, on the measured crop. Blur
    takes the fine scale first, so this rises with focus; how much product is
    in view changes both scales alike, so -- unlike _sharpness -- it stays
    comparable between photos of a moving stream."""
    import numpy as np
    h, w = array.shape[:2]
    x0, y0, x1, y1 = region
    g = array[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)].mean(axis=2)

    def halve(a):
        a = a[:a.shape[0] // 2 * 2, :a.shape[1] // 2 * 2]
        return (a[0::2, 0::2] + a[1::2, 0::2] + a[0::2, 1::2] + a[1::2, 1::2]) / 4

    def lap(a):
        return 4 * a[1:-1, 1:-1] - a[:-2, 1:-1] - a[2:, 1:-1] - a[1:-1, :-2] - a[1:-1, 2:]
    # Pixel-scale detail is mostly sensor noise, the same at any focus: start
    # one scale up, where the edges of larvae and clumps are.
    half = halve(g)
    return float(np.var(lap(half)) / max(np.var(lap(halve(half))), 1e-6))


def _edge_steepness(array, region=(0.10, 0.22, 1.0, 1.0), min_step=20.0):
    """How narrow the edges are, whatever is in view: at each strong edge
    (a gradient peak with a brightness step of at least min_step across a
    9 px window, at half size), the gradient over that step -- ~1 / edge
    width in px -- and the median of the crisper half of them. Neither the
    amount of product nor its brightness moves it, only focus.

    2026-12-05, 40 recent photos with Gaussian blur added: 0.441 sharp
    (photo to photo 0.436-0.446), 0.408 at 1 px blur, 0.344 at 2, 0.245 at 4,
    0.19 wholly blurred. Replaced edge energy, which swung 400-720 with the
    product in view alone, and the fine/coarse ratio (_edge_crispness),
    which rose on a wholly blurred frame. None with too few edges."""
    import numpy as np
    h, w = array.shape[:2]
    x0, y0, x1, y1 = region
    g = array[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)].astype(np.float32).mean(axis=2)
    g = g[:g.shape[0] // 2 * 2, :g.shape[1] // 2 * 2]
    g = (g[0::2, 0::2] + g[1::2, 0::2] + g[0::2, 1::2] + g[1::2, 1::2]) / 4

    def spread(a, r, fn):
        out = a.copy()
        for d in range(1, r + 1):
            for ax in (0, 1):
                out = fn(out, np.roll(a, d, ax))
                out = fn(out, np.roll(a, -d, ax))
        return out

    grad = np.hypot((g[1:-1, 2:] - g[1:-1, :-2]) / 2, (g[2:, 1:-1] - g[:-2, 1:-1]) / 2)
    c = g[1:-1, 1:-1]
    step = spread(c, 4, np.maximum) - spread(c, 4, np.minimum)
    sel = (grad >= spread(grad, 1, np.maximum)) & (step >= min_step) & (grad > 0)
    sel[:5] = sel[-5:] = False
    sel[:, :5] = sel[:, -5:] = False
    if sel.sum() < 500:
        return None
    r = grad[sel] / step[sel]
    return float(np.median(r[r >= np.median(r)]))


def focus_live(port=8000, every_s=30.0):
    """Focus the HQ camera's lens ring by hand on the running line.

    A room-light live view smears the falling product, so this fires the
    flash every 30 s (or as given: focus-live 10) instead and serves the latest frozen frame -- a
    100% crop of the middle -- with a crispness score, at
    http://<pi>:<port>/. Turn the ring a little, watch a few scores, keep the
    position where they run highest. The score moves with what happens to be
    in view, so go by the run of scores (the median of the last three), not
    one. Stop the loop first (sudo systemctl stop caliban-inline); Ctrl+C
    to end.
    """
    import io
    import statistics
    import threading
    from http import server
    from PIL import Image

    s = dict(load_settings(), attempts=3, recharge_s=1.5)
    path = os.path.join(HOME, "captures", "inline", "FOCUS.jpg")
    latest = {"jpg": b"", "text": "starting..."}
    lock = threading.Lock()

    class Handler(server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/frame.jpg"):
                with lock:
                    body, kind = latest["jpg"], "image/jpeg"
            else:
                with lock:
                    text = latest["text"]
                body = (f"<!doctype html><meta http-equiv=refresh content=1>"
                        f"<body style='margin:0;background:#111;color:#eee;font:20px sans-serif;text-align:center'>"
                        f"<p>{text}</p><img src='frame.jpg?{time.time()}' style='max-width:100%'>").encode()
                kind = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    httpd = server.ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"focus view on http://<this pi>:{port}/  (Ctrl+C to stop)", flush=True)

    scores, best = [], 0.0
    try:
        while True:
            keep = {}
            try:
                capture(path, s, log=lambda *_: None, keep=keep)
            except (FlashNotFired, FlashTiming) as e:
                print(f"  {e}", flush=True)
                time.sleep(every_s)
                continue
            a = keep["array"]
            e = _edge_steepness(a)
            h, w = a.shape[:2]
            buf = io.BytesIO()
            Image.fromarray(a[h // 2 - 250:h // 2 + 250, w // 2 - 400:w // 2 + 400, ::-1].copy()).save(
                buf, "JPEG", quality=92)
            if e is None:
                text = "too few edges to score (no product, or far out of focus)"
                print(f"  {text}", flush=True)
            else:
                v = 100 * e
                scores = (scores + [v])[-3:]
                run = statistics.median(scores)
                if len(scores) == 3:
                    best = max(best, run)
                text = f"edge steepness {v:.1f} &nbsp; last 3: <b>{run:.1f}</b> &nbsp; best run so far {best:.1f}"
                print(f"  edge steepness {v:5.1f}   last 3 {run:5.1f}   best {best:5.1f}", flush=True)
            with lock:
                latest["jpg"], latest["text"] = buf.getvalue(), text
            gc.collect()
            time.sleep(every_s)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()


def sweep():
    """Measure where the flash must land on this camera, and save it.

    Fires once per firing moment from 2 ms after the frame timestamp to the
    full exposure before it, 1 ms apart, and reports each photo whole, split
    or unlit. The middle of the longest run of whole photos is saved as
    fire_before_ms. Needed once per camera model: the window depends on how
    fast the sensor reads its rows out.
    """
    s = load_settings()
    whole = []
    leads = list(range(-2, s["exposure_us"] // 1000 + 2))
    print(f"camera {s['camera']}, {s['size'][0]}x{s['size'][1]}, exposure {s['exposure_us'] / 1000:.0f} ms", flush=True)
    for lead in leads:
        notes = []
        try:
            capture(os.path.join(HOME, "captures", "inline", "SWEEP.jpg"),
                    dict(s, fire_before_ms=lead, attempts=1), log=notes.append)
            verdict = "WHOLE"
            whole.append(lead)
        except FlashTiming:
            verdict = "split"
        except FlashNotFired:
            verdict = "no flash"
        detail = notes[-1].split("strips ")[-1].split(" fired")[0] if notes else ""
        print(f"  fire {lead:3d} ms before the timestamp: {verdict:8s} {detail}", flush=True)
        time.sleep(2.0)
    if not whole:
        print("no whole photo at any moment -- is the flash on? nothing saved")
        return
    runs, run = [], [whole[0]]
    for v in whole[1:]:
        if v == run[-1] + 1:
            run.append(v)
        else:
            runs.append(run); run = [v]
    runs.append(run)
    best = max(runs, key=len)
    middle = (best[0] + best[-1]) / 2
    _save_setting("fire_before_ms", middle)
    print(f"whole from {best[0]} to {best[-1]} ms before -> saved fire_before_ms {middle} to {SETTINGS_FILE}")


TUNING_DIRS = ("/usr/share/libcamera/ipa/rpi/pisp", "/usr/share/libcamera/ipa/rpi/vc4")


def daylight_gains(kelvin=5600):
    """colour_gains for light of this colour temperature, from the camera's
    own libcamera tuning file -- the curve its automatic white balance uses.

    A xenon flash is daylight-coloured, ~5500-6000 K, so this gives the
    correction auto white balance would apply in sunlight, with no card at
    all. Written after a white card proved unusable under this flash on the
    HQ camera (2026-10-13): bright enough to clip green and blue while red
    read ~0, with no aperture setting between that and black.

    ct_curve is (kelvin, r/g, b/g) of a grey surface; the gains that make
    that grey neutral are the reciprocals.
    """
    model = ""
    try:
        from picamera2 import Picamera2
        model = (Picamera2.global_camera_info() or [{}])[0].get("Model", "")
    except Exception:
        pass
    tuning = next((os.path.join(d, f"{model}.json") for d in TUNING_DIRS
                   if os.path.exists(os.path.join(d, f"{model}.json"))), None)
    if not tuning:
        raise FileNotFoundError(f"no tuning file for camera {model!r} in {TUNING_DIRS}")
    with open(tuning) as f:
        data = json.load(f)
    awb = next(a["rpi.awb"] for a in data["algorithms"] if "rpi.awb" in a)
    c = awb["ct_curve"]
    pts = sorted((c[i], c[i + 1], c[i + 2]) for i in range(0, len(c) - 2, 3))
    kelvin = max(pts[0][0], min(pts[-1][0], kelvin))
    for (k0, r0, b0), (k1, r1, b1) in zip(pts, pts[1:]):
        if k0 <= kelvin <= k1:
            t = (kelvin - k0) / (k1 - k0) if k1 > k0 else 0.0
            r, b = r0 + t * (r1 - r0), b0 + t * (b1 - b0)
            return [round(1 / r, 3), round(1 / b, 3)], tuning
    raise ValueError("ct_curve could not be interpolated")


def daylight(kelvin=5600):
    gains, tuning = daylight_gains(kelvin)
    _save_setting("colour_gains", gains)
    print(f"colour_gains {gains} for {kelvin} K from {tuning}")
    print(f"saved to {SETTINGS_FILE}")


def white_balance(region=(0.3, 0.3, 0.7, 0.7), passes=12):
    """Set colour_gains so a white or grey card under the flash comes out
    neutral, and save them to SETTINGS_FILE.

    Iterates from the camera's usual gains in damped steps rather than
    measuring once at flat gains (1, 1): through the ISP's colour matrix,
    flat gains on the HQ camera pushed red below zero, it clipped to 0, and
    a one-shot ratio overshot to the 8.0 ceiling (2026-10-13). Small steps
    from a sensible start keep every channel on scale, the same way the tray
    rig's whitebalance converges.

    Measured under the flash because the flash is the light every reading is
    taken in. On a NoIR camera it can only partly correct the colour. Redo it
    whenever the camera, the flash, its diffuser, the tote lining or the
    flash's angle changes. A white card may need the aperture closed down so
    it does not white out; the aperture changes how much light, not its
    colour, so open it again afterwards.
    """
    s = load_settings()
    x0, y0, x1, y1 = region
    gains = list(CAMERA_DEFAULTS.get(s["camera"], {}).get("colour_gains", [1.8, 1.6]))
    for step in range(1, passes + 1):
        keep = {}
        capture(os.path.join(HOME, "captures", "inline", "WB.jpg"),
                dict(s, colour_gains=gains), keep=keep)
        a = keep["array"]
        h, w = a.shape[:2]
        patch = a[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)].reshape(-1, 3).mean(axis=0)
        b, g, r = (float(v) for v in patch)
        print(f"pass {step}: card R {r:.0f}  G {g:.0f}  B {b:.0f}  (gains {gains[0]:.2f}, {gains[1]:.2f})", flush=True)
        # Only true clipping or a dead channel stops it. Thresholds of 235 and
        # 15 left an aperture band too narrow to set by hand on a white card
        # (2026-10-13): a low channel is not a problem -- the next step raises
        # its gain -- and only a channel pinned at the top has lost its ratio.
        if max(r, g, b) >= 248:
            print("  the card is clipping -- close the aperture a little and run this again. Nothing saved.")
            return
        if min(r, g, b) < 3:
            print("  a channel reads zero -- open the aperture a little, or check the card fills "
                  "the centre of the view. Nothing saved.")
            return
        if abs(r - g) <= 0.03 * g and abs(b - g) <= 0.03 * g:
            break
        # Half a correction step each pass (square root of the ratio): the
        # ISP's colour matrix couples the channels, so a full step overshoots.
        gains = [max(0.5, min(8.0, gains[0] * (g / r) ** 0.5)),
                 max(0.5, min(8.0, gains[1] * (g / b) ** 0.5))]
    else:
        print("  not fully neutral after every pass -- saving the closest; run again to refine.")
    _save_setting("colour_gains", [round(gains[0], 3), round(gains[1], 3)])
    print(f"saved colour_gains {[round(gains[0], 3), round(gains[1], 3)]} to {SETTINGS_FILE}")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "sweep":
        sweep()
    elif len(sys.argv) > 1 and sys.argv[1] == "reference":
        save_reference(force="--force" in sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "motion":
        # Calibration: run once with the line running and once stopped, and
        # set motion_threshold between the two sets of scores.
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 8
        for i in range(n):
            print(motion_check(), flush=True)
            time.sleep(2)
    elif len(sys.argv) > 1 and sys.argv[1] == "daylight":
        daylight(int(sys.argv[2]) if len(sys.argv) > 2 else 5600)
    elif len(sys.argv) > 1 and sys.argv[1] == "focus-live":
        focus_live(every_s=float(sys.argv[2]) if len(sys.argv) > 2 else 30.0)
    elif len(sys.argv) > 1 and sys.argv[1] in ("focus", "focus-shots") and load_settings()["camera"] == "imx477":
        print("The HQ camera has no focus motor: focus it by hand on the lens ring "
              "(under the flash, on the running line: python3 flashcam.py focus-live).")
    elif len(sys.argv) > 1 and sys.argv[1] == "focus":
        focus()
    elif len(sys.argv) > 1 and sys.argv[1] == "focus-shots":
        focus_shots()
    elif len(sys.argv) > 1 and sys.argv[1] == "wb":
        region = tuple(float(v) for v in sys.argv[2].split(",")) if len(sys.argv) > 2 else (0.3, 0.3, 0.7, 0.7)
        white_balance(region)
    else:
        out = os.path.join(HOME, "captures", "inline", "TEST.jpg")
        print(capture(out))
        print("saved", out)
