#!/usr/bin/env python3
"""Inline rig capture loop -- photograph the chute, get a reading, feed the screen.

Every few minutes: take a photo, decide what the screen should say
(decide.py), record the reading, and write the answer into
~/inline_state.json for screen.py to show. In between, record the operator's
confirmations from ~/inline_acks.jsonl against the readings they answer.

The Pi only ever reaches out: nothing on the plant network or in the cloud
calls in. Nobody asks for a photo -- the loop takes one on its own schedule,
set by next_in_s in every answer (from system_config.inline_settings).

Caliban's App Service decided and recorded until 2026-11-02, and was deleted
in November 2026; its CALIBAN_URL path is gone from this file.

Setup (see README.md):
    /etc/caliban-inline.env
        INLINE_API_KEY=...                 # must match SGSC's rig-upload key
        ARIEL_RIG_DB_URL=postgresql://...  # login ariel_rig; needs python3-psycopg2
        ARIEL_DECIDES=1                    # required: the loop refuses to start
                                           # without it
        INLINE_FAKE_PHOTO=/path/to.jpg     # optional: send this file instead of
                                           # using the camera, to test the chain

The photo itself is flashcam.py: a long exposure with the flash fired while
every row of the rolling shutter is exposing, checked for "lit" and "lit
evenly" before it is sent anywhere.
"""

import json
import os
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

import decide
import flashcam
import ignition
import screen

INLINE_API_KEY = os.environ.get("INLINE_API_KEY", "")
FAKE_PHOTO = os.environ.get("INLINE_FAKE_PHOTO", "")

HOME = os.path.expanduser("~")
STATE_FILE = os.path.join(HOME, "inline_state.json")
ACK_FILE = os.path.join(HOME, "inline_acks.jsonl")
# How many lines of ACK_FILE Caliban has confirmed receiving.
ACK_SENT_FILE = os.path.join(HOME, "inline_acks.sent")
# Inside ~/captures because screen.py serves photos from there and nowhere
# else. Full-resolution originals stay on the Pi; Caliban keeps a review copy.
CAPTURE_DIR = os.path.join(HOME, "captures", "inline")

DEFAULT_INTERVAL_S = 300
TICK_S = 5                 # how often confirmations are checked for
# Photos on a fixed grid (2026-11-10, Tim: every 15 s exactly, for the 15 s
# trial). Each reading is due interval_s after the last one's slot, and the
# loop wakes on that moment rather than on its next 5 s tick (which made 15 s
# come out at 16-17 s). A reading takes ~7 s (6.8 median, 7.5 at p90 on
# 2026-11-08..09); about 1 in 20 took over 15 s. When one runs over, the next
# may still start up to SLOT_GRACE_S late; later than that its slot is skipped
# and the photo after is taken on time, so every gap is a whole number of
# intervals, give or take the grace. Skips are counted per day in
# state["slot_skips"].
SLOT_GRACE_S = 3
# Forwarding confirmations and the mirror take a network call each; not
# started with less than this left before a slot.
HOUSEKEEPING_S = 2
HISTORY_KEEP = 600         # the screen's two-hour trend at a reading every 15 s, with margin
# A capture is a few seconds; with every flash retry used (6 tries, 10 s
# apart, flashcam.DEFAULTS) about 65 s. Past this, libcamera has wedged inside
# this process and nothing here can free it -- see watchdog.
CAMERA_WATCHDOG_S = 120


def log(message):
    print(f"{datetime.now().isoformat(timespec='seconds')}  {message}", flush=True)


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


# --- State file ---------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    """Atomically: screen.py polls every two seconds and must never read half
    a file. rename() over the old one is atomic on the same filesystem."""
    state["updated_at"] = iso(now_utc())
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def set_health(state, **parts):
    health = state.setdefault("health", {"camera": "ok", "flash": "ok", "network": "ok"})
    message = parts.pop("message", None)
    health.update(parts)
    # One line under the chips: the latest message of a part still not ok
    # (messages, by part; "_" for one tied to no part, as "Analyse refusée").
    # A network blip's message must not hide the flash fault under it, nor
    # outlive the network coming back.
    msgs = health.setdefault("messages", {"_": health["message"]} if health.get("message") else {})
    for k, v in parts.items():
        if v == "ok":
            msgs.pop(k, None)
    if message is not None:
        bad = [k for k, v in parts.items() if v != "ok"]
        key = bad[0] if len(bad) == 1 else "_"
        msgs.pop(key, None)
        msgs[key] = message
    if message is None and all(health.get(k) == "ok" for k in ("camera", "flash", "network")):
        msgs.clear()
    if msgs:
        health["message"] = list(msgs.values())[-1]
    else:
        health.pop("message", None)


def clear_health(state, *parts):
    """Back to ok for each part now in "fail"/"down" -- something just showed
    it working. A warning set just before a stop otherwise stayed up for the
    whole stop: only an analysed reading cleared it, and a stop has none (and
    Ignition's heartbeats said FAULT instead of NO_PRODUCT all along)."""
    health = state.get("health") or {}
    bad = {k: "ok" for k in parts if health.get(k) in ("fail", "down")}
    if bad:
        log("health: " + ", ".join(bad) + " working again")
        set_health(state, **bad)


# --- Camera -------------------------------------------------------------------

class watchdog:
    """Exit if the camera never returns, so systemd restarts the loop with a
    fresh camera session. Same reasoning as the tray poller's watchdog: after a
    CSI fault libcamera waits forever for a frame, inside this process."""

    def __enter__(self):
        def fire():
            log(f"watchdog: capture exceeded {CAMERA_WATCHDOG_S}s -- restarting")
            os._exit(3)
        self.timer = threading.Timer(CAMERA_WATCHDOG_S, fire)
        self.timer.daemon = True
        self.timer.start()

    def __exit__(self, *exc):
        self.timer.cancel()
        return False


# Room light's share of a photo above which the screen says so. Room light is
# recorded over the whole exposure while the product moves, so it lands as a
# smear over the flash-frozen image; ~0.2 was measured with the tote in place
# (2026-10-05). Much above that, the cover has probably been knocked.
AMBIENT_SHARE_WARN = 0.35


def take_photo(reading_id, state=None):
    """A flash-lit photo of the chute -> (path, what flashcam measured).
    Raises flashcam.FlashNotFired / FlashTiming when the flash did not light
    it properly. With state, every firing is counted (count_flash)."""
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    path = os.path.join(CAPTURE_DIR, f"{reading_id}.jpg")
    if FAKE_PHOTO:
        shutil.copyfile(FAKE_PHOTO, path)
        return path, {}
    settings = flashcam.load_settings()
    try:
        with watchdog():
            measured = flashcam.capture(path, settings, log=log)
    except (flashcam.FlashNotFired, flashcam.FlashTiming) as e:
        if state is not None:
            count_flash(state, settings["attempts"], None, lit=isinstance(e, flashcam.FlashTiming),
                        missed=getattr(e, "missed", None))
        raise
    if state is not None:
        count_flash(state, measured.get("attempts", 1), measured)
    if measured.get("attempts", 1) > 1:
        log(f"{reading_id}: needed {measured['attempts']} flash attempts")
    return path, measured


# Flash health over its life. The TT520III has no published lifetime, and from
# 2026-11-07 it may fire every 15 s instead of every minute (at 1/128 the tube
# itself barely wears; the charging circuit and capacitor are the unknowns). So
# every firing is counted, and each day keeps what ageing would move: firings,
# photos, retries (a photo that took more than one firing), failures (none of
# the attempts lit it), uneven (it lit, but never a whole frame: the timing, or
# a keep-alive over the empty chute), and the average flash gain (photo brightness minus room
# light) with the average flash_level and product share beside it -- the gain
# also moves with what is in the chute, so read it against those. A slow fall
# in gain, or retries climbing, is the warning, weeks before it stops.
# Kept in the state file, so mirrored with it to inline_rig_status.
FLASH_DAYS_KEPT = 60

# Flash wear (2026-11-13). The first TT520III died after ~30,000 firings in
# five weeks: when it fired it was as bright as ever, but from 11-10 more and
# more triggers lit nothing -- retries, then empty photo slots (0.8 % on
# 11-11, 5 % on 11-12, 12 % in its last two hours) -- until none did. Two
# things are kept for the doctor's flash check: flash_recent, the last
# FLASH_RECENT_N reading captures as one letter each (o first try, r retried,
# f no photo, u lit but never a whole frame), for the miss rate; and
# flash_unit, the firings since this flash went in, reset when the doctor's
# « Flash remplacé » leaves FLASH_SWAP_FILE (the loop owns the state file, so
# the doctor asks rather than writing it). Keep-alives count towards the unit
# but not the rate: over the empty chute they are often uneven when fine.
FLASH_RECENT_N = 200
FLASH_SWAP_FILE = os.path.join(HOME, "flash_replaced")


def flash_unit(state):
    """This flash's firing count, started or restarted as FLASH_SWAP_FILE says."""
    if os.path.exists(FLASH_SWAP_FILE):
        try:
            with open(FLASH_SWAP_FILE) as f:
                since = f.read().strip()
            os.remove(FLASH_SWAP_FILE)
        except OSError:
            since = ""
        state["flash_unit"] = {"since": since or iso(now_utc()), "flashes": 0}
        state["flash_recent"] = ""
        log("flash replaced: firing count and miss rate start again")
    # Before the first « Flash remplacé », counting starts with this code
    # (the spare went in on 2026-11-13, a few hundred firings earlier).
    return state.setdefault("flash_unit", {"since": iso(now_utc()), "flashes": 0})


def count_skipped(state, n):
    """Add n skipped photo slots (SLOT_GRACE_S) to today's count, 14 days kept."""
    today = datetime.now().date().isoformat()
    days = state.setdefault("slot_skips", [])
    if not days or days[-1].get("d") != today:
        days.append({"d": today, "n": 0})
        del days[:-14]
    days[-1]["n"] += n


def count_flash(state, firings, measured, keepalive=False, lit=False, missed=None):
    """Add one capture's firings to today's tally and the lifetime total.
    measured: what flashcam.capture returned, None when no photo came of it;
    lit then says whether the flash fired at all (FlashTiming) or not.
    missed: the attempts that gave no photo, by kind (flashcam.capture's
    "missed", or the exception's), counted as miss_no_flash / miss_split --
    the flash not firing, against it firing at the wrong moment."""
    today = datetime.now().date().isoformat()
    days = state.setdefault("flash_days", [])
    if not days or days[-1].get("d") != today:
        days.append({"d": today, "flashes": 0, "photos": 0, "retries": 0, "failed": 0, "uneven": 0,
                     "keepalive": 0})
        del days[:-FLASH_DAYS_KEPT]
    day = days[-1]
    total = state.setdefault("flash_total", {"since": iso(now_utc()), "flashes": 0})
    firings = max(1, int(firings or 1))
    day["flashes"] += firings
    total["flashes"] += firings
    flash_unit(state)["flashes"] += firings
    if keepalive:
        day["keepalive"] += 1
    else:
        mark = ("u" if lit else "f") if measured is None else ("r" if firings > 1 else "o")
        state["flash_recent"] = (state.get("flash_recent", "") + mark)[-FLASH_RECENT_N:]
    if missed is None and measured is not None:
        missed = measured.get("missed")
    if isinstance(missed, dict):
        for kind in ("no_flash", "split"):
            day["miss_" + kind] = day.get("miss_" + kind, 0) + int(missed.get(kind) or 0)
    if measured is None:
        day["uneven" if lit else "failed"] += 1
        return
    day["photos"] += 1
    if firings > 1:
        day["retries"] += 1

    def average(key, value):
        if not isinstance(value, (int, float)):
            return
        n = day.get(key + "_n", 0) + 1
        day[key + "_n"] = n
        day[key] = round(day.get(key, 0.0) + (value - day.get(key, 0.0)) / n, 3)

    if not keepalive:
        # Over product only: a keep-alive over the empty chute is far darker.
        mean, ambient = measured.get("mean"), measured.get("ambient")
        if isinstance(mean, (int, float)) and isinstance(ambient, (int, float)):
            average("gain", mean - ambient)
        average("product", measured.get("product"))
    average("level", measured.get("flash_level"))


# Flash strength (flashcam.flash_level: against the empty-chute reference,
# ~1.0 healthy) below which the batteries are tiring. Two readings in a row,
# so one odd frame does not send someone for batteries.
FLASH_LOW_LEVEL = 0.85

# OFF since 2026-10-13. The level is measured on bare chute against a photo of
# the chute clean, and a chute that has run product is never that clean: a
# film of grey dust darkens it without changing its colour. The first day read
# 0.70-0.78 all day, stopped or running, with no trend -- dust, not batteries,
# and the screen told the floor to change good batteries. Levels are still
# recorded (flash_levels, and the log) to design a replacement that needs
# nothing fitted to the chute. A flash that does not fire is still caught --
# FlashNotFired / a black photo -- and does not depend on any of this.
FLASH_LOW_WARN = False


def judge_flash(state, level):
    if level is None:
        return
    levels = state.setdefault("flash_levels", [])
    levels.append(level)
    del levels[:-60]
    if FLASH_LOW_WARN and len(levels) >= 2 and all(v < FLASH_LOW_LEVEL for v in levels[-2:]):
        set_health(state, flash="low", message="Flash plus faible que d'habitude — changer les piles du flash")
    elif state.get("health", {}).get("flash") == "low":
        set_health(state, flash="ok")


# --- Caliban ------------------------------------------------------------------

def detect_burst(paths):
    """The MEO detector's numbers for each photo of a burst (meo_detect.py),
    as Caliban's detecteur field wants them, or None when the detector cannot
    run here (onnxruntime or the model missing) or fails -- Caliban then
    decides as its settings say (prompts, or a refusal)."""
    global _detector_missing
    if _detector_missing:
        detector_status.clear(); detector_status.update(ok=False, at=iso(now_utc()), error=_detector_missing)
        return None
    global _background, _measured
    try:
        import meo_detect
        # One background for the life of the loop: the photos of the last
        # few readings, so dust stuck to the chute is told from product
        # falling through (meo_detect.Background). Caliban uses the dust-free
        # numbers when its inline_settings.dust_mask is on.
        if _background is None:
            _background = meo_detect.Background()
        photos = []
        for p in paths:
            photos.append(meo_detect.measure(p, _background, extras=_measured % EXTRAS_EVERY == 0))
            _measured += 1
    except ImportError as e:
        log(f"MEO detector not available ({e}): readings go without it")
        _detector_missing = f"absent : {e}"
        detector_status.clear(); detector_status.update(ok=False, at=iso(now_utc()), error=_detector_missing)
        return None
    except Exception as e:
        log(f"MEO detector failed: {type(e).__name__}: {e}")
        detector_status.clear(); detector_status.update(ok=False, at=iso(now_utc()), error=f"{type(e).__name__}: {e}"[:200])
        return None
    detector_status.clear(); detector_status.update(ok=True, at=iso(now_utc()), error=None, version=meo_detect.version(),
                           photos=len(photos), s=round(sum(p["ms"] for p in photos) / 1000, 1))
    # Camera view and focus, over the last VIEW_HISTORY photos, for the doctor
    # (check_view, check_focus): one burst can be a heavy flow hiding the lip.
    # Kept as three short lists, oldest first: the state also goes to the
    # mirror screen every minute. "seen": the photo had a background to look
    # on (None before it has one), and the lip showed on it.
    for p in photos:
        v = p.get("view")
        _view_history.append((None if v is None else v.get("off"),
                              None if v is None else v.get("off") is not None, p.get("crisp")))
    del _view_history[:-VIEW_HISTORY]
    view = meo_detect.load_view()
    lip = view.get("lip")
    detector_status["view"] = {"off": [h[0] for h in _view_history], "seen": [h[1] for h in _view_history],
                               "crisp": [h[2] for h in _view_history], "source": view.get("source"),
                               "fitted_at": view.get("at"), "angle": (lip or {}).get("angle")}
    # The measured area, the dust strip and the lip, as fractions of the
    # photo, for SGSC to outline.
    out = {"version": meo_detect.version(), "photos": photos,
           "crop": [meo_detect.CROP_LEFT, meo_detect.CROP_TOP],
           "strip_outline": [list(p) for p in meo_detect.STRIP]}
    if lip:
        out["lip_outline"] = meo_detect.lip_outline(lip)
    return out


_detector_missing = None
_background = None
# The recorded-only larva length (meo_detect.measure extras) on every
# EXTRAS_EVERY-th photo, not every photo: a 45-min lab window still gets ~45
# of them. What decides is measured on every photo -- since 2026-11-20 that
# includes the full frame's extra tiles ("sud"), the other half of what
# extras used to cost (2.3 s a photo with both on Ariel, 2026-11-16).
EXTRAS_EVERY = 3
_measured = 0
# Photos the doctor's view and focus checks look back over: ~30 minutes at a
# photo every 20 s.
VIEW_HISTORY = 90
_view_history = []
# The last burst's detector result, kept in the state file for the doctor
# (doctor.py check_detector): ok, when, how long, or what went wrong.
detector_status = {}


# Fixed turns per instruction, when an ack does not say (Caliban TURN_UNITS).
LADDER_CM = {"increase_medium": 4, "increase_major": 4}
LADDER_QT = {"increase_medium": 2, "increase_major": 2}
# Confirmed turns further apart than this are not one run of turns.
RUN_GAP_S = 90 * 60
# A run of DIMINUER older than this is over: a new shift starts afresh.
DECREASE_RUN_MAX_S = 4 * 3600
# A line stop at least this long also ends it: after a restart the chute
# carries different product, so the DIMINUER turns before it say nothing
# about now (2026-11-15: three in a row held DIMINUER back for hours).
LINE_STOP_RESET_S = 10 * 60


def turns_confirmed():
    """How many turns (adjusted / set) the ack file holds so far."""
    try:
        return sum(1 for a in screen.read_acks() if a.get("choice") in ("adjusted", "set"))
    except Exception:
        return 0


def ack_runs(acks, history, decrease_below, unit="cm", reset_at=None):
    """(increase_run, decrease_run) for Caliban's turn limits (app/main.py
    inline_turn), from the confirmations, newest last; increase_run in
    `unit` ("cm" or "quarter"), from turns confirmed in that unit only.

    increase_run_cm: cm anticlockwise over the AUGMENTER turns confirmed one
    after another, each within RUN_GAP_S of the next and of now -- the handle
    has an end, and the run is how far towards it this episode has gone.
    decrease_run: DIMINUER turns confirmed one after another, ended by any
    other confirmation, by a pooled ME% at decrease_below or above after the
    last of them (history), by being over DECREASE_RUN_MAX_S old, or by a
    line stop of LINE_STOP_RESET_S or more ending after it (reset_at, ISO)."""
    now = now_utc()

    def at(a):
        try:
            return datetime.fromisoformat(a["at"])
        except (KeyError, TypeError, ValueError):
            return None

    run_cm, newer = 0, now
    for a in reversed(acks):
        t, ins = at(a), a.get("instruction") or ""
        if t is None or not ins.startswith("increase") or a.get("choice") not in ("adjusted", "set") \
                or (newer - t).total_seconds() > RUN_GAP_S:
            break
        key, ladder, base = ("turn_qt", LADDER_QT, 1) if unit == "quarter" else ("turn_cm", LADDER_CM, 2)
        if (a.get("turn_unit") or "cm") != unit:
            break   # turns counted the other way: a new run
        try:
            run_cm += max(0, int(a.get(key) or ladder.get(ins, base)))
        except (TypeError, ValueError):
            run_cm += ladder.get(ins, base)
        newer = t

    reset = at({"at": reset_at}) if reset_at else None
    run = 0
    for a in reversed(acks):
        t = at(a)
        if t is None or a.get("instruction") != "decrease" or a.get("choice") != "adjusted" \
                or (now - t).total_seconds() > DECREASE_RUN_MAX_S:
            break
        if reset and t < reset:
            break
        if run == 0 and decrease_below is not None:
            # Over a full window only (screen._decrease_overtaken's rule): the
            # first decisions after the settle pool one or two photos, and one
            # noisy photo at decrease_below ended the run, so decrease_pause
            # never held (2026-11-29..12-06: 11 DIMINUER within 15 min this way).
            back = [p for p in history or [] if p.get("decision_pct") is not None
                    and (p.get("at") or "") > a["at"] and p["decision_pct"] >= decrease_below
                    and (p.get("decision_n") is None or p["decision_n"] >= (p.get("decision_min") or 1))]
            if back:
                break
        run += 1
    return run_cm, run


def request_reading(reading_id, paths, covers=None, det=None, state=None,
                    record_only=None, record_all=False):
    """POST the photo, or a burst of them (the first as `file`, the rest as
    `more`, judged together by a group prompt), with each photo's product
    coverage when measured. Returns (reply or None,
    http_error_detail or None). Raises requests.RequestException when
    Caliban could not be reached."""
    paths = [paths] if isinstance(paths, str) else list(paths)
    # The operator's last confirmation, so Caliban starts its decision window
    # after it (app/main.py inline_decision): the readings from before an
    # adjustment describe a setting that is gone. Sent as seconds ago on this
    # Pi's own clock, so it is right even while the clock itself is not.
    data = {"reading_id": reading_id}
    # record_all (flashcam DEFAULTS): "arret" / "mince" = record this one
    # without an instruction; tout = record, never refuse, too little product.
    if record_all:
        data["tout"] = "1"
    if record_only:
        data["enregistrement_seul"] = record_only
    if det:
        data["detecteur"] = json.dumps(det)
    if covers and any(c is not None for c in covers):
        data["couverture"] = ",".join("" if c is None else f"{c:.3f}" for c in covers)
    acks = screen.read_acks()
    if acks:
        try:
            at = datetime.fromisoformat(acks[-1]["at"])
            data["since_ack_s"] = str(max(0, int((now_utc() - at).total_seconds())))
            data["last_ack_instruction"] = acks[-1].get("instruction") or ""
        except (KeyError, TypeError, ValueError):
            pass
        # What that turn was and the runs before it, for Caliban to size the
        # next turn from and to stop asking before the handle's end.
        last = acks[-1]
        data["last_ack_choice"] = last.get("choice") or ""
        for key in ("decision_pct", "turn_cm", "turn_qt"):
            if last.get(key) is not None:
                data[f"last_ack_{key}"] = str(last[key])
        state = state or {}
        below = (state.get("thresholds") or {}).get("decrease_below")
        run_cm, run = ack_runs(acks, state.get("history"), below, "cm",
                               reset_at=(state.get("line") or {}).get("stop_reset_at"))
        run_qt, _ = ack_runs(acks, state.get("history"), below, "quarter")
        data["increase_run_cm"], data["increase_run_qt"], data["decrease_run"] = str(run_cm), str(run_qt), str(run)
    try:
        return decide.record(data, paths, INLINE_API_KEY, log), None
    except decide.Refused as e:
        return None, f"{e.status}: {e.detail}"
    except Exception as e:
        if decide.unreachable(e):
            # Shown as no connection, exactly as Caliban out of reach was.
            raise requests.ConnectionError(f"database: {type(e).__name__}: {e}") from e
        raise


def forward_acks():
    """Send confirmations Caliban has not acknowledged yet. Safe to repeat:
    Caliban ignores a confirmation it already has."""
    try:
        with open(ACK_FILE) as f:
            lines = [l for l in f.read().splitlines() if l.strip()]
    except FileNotFoundError:
        return
    try:
        with open(ACK_SENT_FILE) as f:
            sent = int(f.read().strip() or 0)
    except (OSError, ValueError):
        sent = 0
    if sent >= len(lines):
        return
    batch = []
    for l in lines[sent:]:
        try:
            batch.append(json.loads(l))
        except ValueError:
            log(f"skipping unreadable confirmation line: {l[:80]}")
    if batch:
        decide.record_acks(batch)
    with open(ACK_SENT_FILE, "w") as f:
        f.write(str(len(lines)))
    log(f"forwarded {len(batch)} confirmation(s)")


# --- Mirror for SGSC -----------------------------------------------------------
#
# What the touchscreen shows, sent to Caliban (/inline/state) so SGSC's
# destoner-mirror.html can show the same screen anywhere. Sent when it would
# change and at least once a minute, so the mirror can tell a quiet line from
# a rig that has stopped reporting. Best-effort: a failure costs the mirror's
# freshness, never a reading.

MIRROR_EVERY_S = 60
_mirror = {"sig": None, "at": 0.0, "failing": False}


def mirror_state(state):
    acks = screen.read_acks()
    by_reading, setting = screen.summarise_acks(acks)
    payload = {k: v for k, v in state.items() if k not in ("flash_levels", "updated_at")}
    shown = screen.shown_reading(state, by_reading, acks[-1] if acks else None)
    payload["shown"] = shown
    payload["ack"] = by_reading.get(shown.get("id")) if shown.get("id") else None
    payload["setting"] = setting
    sig = json.dumps(payload, sort_keys=True, default=str)
    if sig == _mirror["sig"] and time.monotonic() - _mirror["at"] < MIRROR_EVERY_S:
        return
    try:
        decide.set_status(payload)
        _mirror.update(sig=sig, at=time.monotonic())
        # Supabase answered: the network is up, readings or not (a stop has
        # none to clear it). Shown on the next mirror, a minute later at most.
        clear_health(state, "network")
        if _mirror["failing"]:
            log("mirror state sent again")
        _mirror["failing"] = False
    except Exception as e:
        if not _mirror["failing"]:
            log(f"mirror state not sent: {type(e).__name__}: {e}")
        _mirror["failing"] = True


# --- One reading --------------------------------------------------------------

# While the line is stopped or the chute empty, look again this often. The
# motion check costs no flash and no Azure call, so it can be frequent.
IDLE_RECHECK_S = 60
# Set by take_reading when the dryer gate paused it (gate_says): that wait,
# like IDLE_RECHECK_S, is not a photo slot, so the next one is off the grid.
idle_wait_now = [False]


def keep_flash_awake(state, cam_settings):
    """During a stop: a keep-alive photo every keepalive_s.

    The TT520III falls into a sleep only its button wakes after ~10 min with
    no trigger; a stop must not leave it there for the restart. A photo
    rather than a bare trigger: over the stopped (usually empty) chute it is
    the cleanest measure of the batteries, and it catches a flash that has
    gone to sleep anyway -- before the line restarts."""
    last = state.get("last_flash_at")
    if last and (now_utc() - datetime.fromisoformat(last)).total_seconds() < cam_settings["keepalive_s"]:
        return
    try:
        try:
            with watchdog():
                m = flashcam.capture(os.path.join(CAPTURE_DIR, "KEEPALIVE.jpg"),
                                     dict(cam_settings, attempts=2), log=log)
        except (flashcam.FlashNotFired, flashcam.FlashTiming) as e:
            count_flash(state, 2, None, keepalive=True, lit=isinstance(e, flashcam.FlashTiming),
                        missed=getattr(e, "missed", None))
            raise
        count_flash(state, m.get("attempts", 1), m, keepalive=True)
        state["last_flash_at"] = iso(now_utc())
        log(f"keep-alive flash (flash level {m.get('flash_level')})")
        judge_flash(state, m.get("flash_level"))
        clear_health(state, "flash", "camera")
    except flashcam.FlashTiming:
        # The flash fired, and waking it is all a keep-alive is for. Over an
        # empty chute the light falls unevenly (darker at the top,
        # 2026-10-19), which fails the even-frame check meant for readings;
        # on time, that is not a failure here.
        state["last_flash_at"] = iso(now_utc())
        log("keep-alive flash (fired; frame uneven over the empty chute)")
        if state.get("health", {}).get("flash") == "fail":
            set_health(state, flash="ok")
    except flashcam.FlashNotFired:
        log("keep-alive: the flash did not fire")
        set_health(state, flash="fail",
                   message="Le flash ne se déclenche pas — vérifier qu'il est allumé (appuyer sur un bouton) et ses piles")
    except Exception as e:
        log(f"keep-alive failed: {type(e).__name__}: {e}")


# While running, the gate is asked at the first photo with too little product
# (gate_says(empty=True)) and, as a backstop, this often: a stop that leaves
# product lying in view (11-22: a flat ~55k px for hours) never shows an
# empty photo, and there is no motion check any more to catch it. The
# backstop pauses only past gate_hold_max_s of quiet (see gate_says).
GATE_BACKSTOP_S = 600
# After the bridge fails to answer, the motion check decides this long.
GATE_ERROR_S = 300


def gate_says(state, cam_settings, now=None, empty=False):
    """What the dryer gate says about photographing now (decide.py
    "gate_pause", sent in every answer): (paused, wait_s).

    Tim, 2026-11-29: photos run on until the first one with too little
    product (empty=True); only then is the gate asked, and with no opening
    for gate_hold_after_s the readings pause -- so the whole tail is read,
    however long it is full (on the new destoner it was still full 4-6 min
    after the last opening, 11-28 evening).

    paused True: no photo -- paused as above, for as long as the gate stays
    quiet (no gate, no product; 11-16 was rework with the dryer off), or
    reopened less than gate_resume_s ago (the product reaches the chute
    ~3 min after the opening). The flash is kept awake (keepalive_s,
    unchanged) and the next look is in wait_s. paused False: photograph,
    without the motion check. None: off, or no answer from the bridge in the
    last GATE_ERROR_S: the motion check decides, as before, so a bridge that
    is down never blinds the rig.

    The plant's server is read: while running, at an empty photo and every
    GATE_BACKSTOP_S (~144 a day); while paused every gate_poll_s, every
    3 x gate_poll_s once the gate has been quiet past gate_hold_max_s (a
    weekly shutdown: ~480 a day, not 1,440)."""
    p = state.get("gate_pause")
    if not p or FAKE_PHOTO:
        return None, None
    now = time.time() if now is None else now
    g = state.setdefault("gate", {})
    last = g.get("last_open")
    quiet = now - last if last else None
    if g.get("resume_at"):
        if now < g["resume_at"]:
            return True, max(5, min(p["gate_poll_s"], g["resume_at"] - now))
        resumed(state, g)
        return False, None
    asked = g.get("asked_at") or 0
    if g.get("paused"):
        long_pause = quiet is not None and quiet > p["gate_hold_max_s"]
        due = now - asked >= p["gate_poll_s"] * (3 if long_pause else 1)
    else:
        if now < (g.get("error_until") or 0):
            return None, None
        # After a failed ask, ask again as soon as error_until is past: until
        # an answer comes back the gate is unknown (None, the motion check),
        # never "feeding" -- take_reading clears a motion-check stop on False.
        due = empty or bool(g.get("error")) or now - asked >= GATE_BACKSTOP_S
        if not due:
            return False, None
    if due and g.get("paused"):
        # No readings while paused, so no answers to carry the settings: read
        # them (Supabase, not the plant's server), or switching the pause
        # off -- for rework with the dryer off -- would never land.
        try:
            p = decide.gate_pause_settings()
        except Exception as e:
            log(f"gate pause: settings not read ({type(e).__name__}: {e})")
        state["gate_pause"] = p
        if not p:
            return end_pause(state, g, "switched off")
    if due:
        ans = decide.gate_openings(p, max_age_s=0)
        g["asked_at"] = now
        if ans.get("error"):
            g["error"] = ans["error"]
            g["error_until"] = now + GATE_ERROR_S
            return end_pause(state, g, "no answer from the gate")
        g.pop("error", None)
        g.pop("error_until", None)
        opens = ans.get("openings") or []
        last = max(opens) if opens else min(ans.get("from") or now, last or now)
        g["last_open"] = last
        quiet = now - last
    if quiet is None:
        return None, None
    # An empty photo pauses at gate_hold_after_s; the backstop, with product
    # still in view, only once the gate has been quiet gate_hold_max_s -- the
    # tail is read as long as it carries product, however long that is.
    pause_at = p["gate_hold_after_s"] if (empty or g.get("paused")) else p["gate_hold_max_s"]
    if quiet >= pause_at:
        if not g.get("paused"):
            g.update(paused=True, since=now)
            log(f"gate quiet {quiet / 60:.0f} min" + (" at an empty photo" if empty else "")
                + ": no photos until it opens again")
            line = state.setdefault("line", {})
            line.update(running=False, since=iso(now_utc()), by="gate")
            withdraw_pending(state, "gate pause")
        # Looked at every gate_poll_s even when the server is read less often,
        # so the keep-alive is never late (the flash sleeps after ~10 min).
        keep_flash_awake(state, cam_settings)
        return True, p["gate_poll_s"]
    if g.get("paused"):
        # Opened again: photos from gate_resume_s after that opening.
        g.update(paused=False, resume_at=last + p["gate_resume_s"])
        log(f"gate opened again: photos from {p['gate_resume_s']} s after the opening")
        if now < g["resume_at"]:
            return True, max(5, g["resume_at"] - now)
        resumed(state, g)
    return False, None


def empty_photo_wait(state, cam_settings):
    """Seconds to the next look after a photo with too little product: the
    gate is asked now (gate_says), and with no opening for
    gate_hold_after_s the readings pause; otherwise look again in
    IDLE_RECHECK_S, as before."""
    paused, wait_s = gate_says(state, cam_settings, empty=True)
    if paused:
        idle_wait_now[0] = True
        return int(wait_s)
    return IDLE_RECHECK_S


def withdraw_pending(state, why):
    """A stop ends any turn nobody confirmed: after it the chute carries other
    product, and screen.shown_reading would otherwise bring that turn back
    for up to PENDING_MAX_S once the readings resume (it only hid it while
    the latest reading carried gate_hold). decide.py asks again if needed."""
    p = state.pop("pending", None)
    if p and p.get("id"):
        log(f"{why}: unconfirmed {p.get('instruction')} from {p['id']} withdrawn")


def resumed(state, g):
    """The pause is over: the line counts as running again, and a pause of
    LINE_STOP_RESET_S or more ends any run of DIMINUER, as a stop seen by the
    motion check does (line_running)."""
    since = g.get("since")
    g.pop("resume_at", None)
    g.pop("since", None)
    line = state.setdefault("line", {})
    line.update(running=True, since=None, by=None)
    if since and time.time() - since >= LINE_STOP_RESET_S:
        line["stop_reset_at"] = iso(now_utc())
        log(f"gate pause of {(time.time() - since) / 60:.0f} min: DIMINUER count reset")
    log("gate: photos again")


def end_pause(state, g, why):
    """Back to the motion check (no answer, or the gate quiet too long)."""
    if g.get("paused") or g.get("resume_at"):
        log(f"gate pause ended: {why}; the motion check decides")
        g.update(paused=False)
        g.pop("resume_at", None)
        g.pop("since", None)
        line = state.setdefault("line", {})
        if line.get("by") == "gate":
            line.update(running=None, since=None, by=None)
    return None, None


def line_running(state, cam_settings):
    """True / False / None (too dark to tell). Updates state["line"] and,
    during a stop, keeps the flash awake. A camera fault here is not a reason
    to skip a reading: it returns None and the flash capture goes ahead."""
    if FAKE_PHOTO:
        return True
    try:
        with watchdog():
            m = flashcam.motion_check(cam_settings)
    except Exception as e:
        log(f"motion check failed: {type(e).__name__}: {e}")
        return None
    running = m["running"]
    line = state.setdefault("line", {})
    if running is False:
        if line.get("running") is not False:
            line["since"] = iso(now_utc())
            log(f"line stopped (motion {m['score']}, light {m['brightness']})")
            withdraw_pending(state, "line stopped")
        line.update(running=False, motion=m["score"])
        keep_flash_awake(state, cam_settings)
    else:
        if line.get("running") is False:
            log(f"line running again (motion {m['score']})")
            try:
                stopped_s = (now_utc() - datetime.fromisoformat(line["since"])).total_seconds()
            except (KeyError, TypeError, ValueError):
                stopped_s = 0
            if stopped_s >= LINE_STOP_RESET_S:
                # Ends any run of DIMINUER confirmed before the stop (ack_runs).
                line["stop_reset_at"] = iso(now_utc())
                log(f"stop of {stopped_s / 60:.0f} min: DIMINUER count reset")
        line.update(running=True if running else None, motion=m["score"], since=None)
    return running


def take_reading(state):
    """Returns seconds until the next one."""
    reading_id = datetime.now().strftime("IL-%Y%m%d-%H%M%S")
    interval = state.get("interval_s") or DEFAULT_INTERVAL_S
    cam_settings = flashcam.load_settings()

    # No flash and no analysis while nothing is moving: a stopped line, or an
    # empty chute. Too dark to tell (None) is treated as running -- a wasted
    # reading is cheaper than a missed one. With record_all the photo is
    # taken anyway and recorded without an instruction (flashcam DEFAULTS).
    record_all = bool(cam_settings.get("record_all"))
    # The dryer gate first (decide.py "gate_pause"): quiet, no photo and no
    # flash; feeding, no motion check. Unknown: the motion check, as before.
    paused, wait_s = gate_says(state, cam_settings)
    idle_wait_now[0] = bool(paused)
    if paused and not record_all:
        return int(wait_s)
    line = state.setdefault("line", {})
    if paused is False and line.get("running") is False:
        # The gate says feeding and the motion check is skipped, so a stop the
        # motion check saw while the gate went unanswered would otherwise stay
        # on screen for good (2026-12-06: LIGNE ARRETEE from 08:20 over a full,
        # running chute). Not a real stop: no DIMINUER reset.
        log("gate feeding: clearing a stop left by the motion check")
        line.update(running=True, since=None, by=None)
    stopped = paused is True or (paused is None and line_running(state, cam_settings) is False)
    if stopped and not record_all:
        return IDLE_RECHECK_S
    idle_wait = interval if record_all else IDLE_RECHECK_S

    try:
        path, measured = take_photo(reading_id, state)
    except flashcam.FlashNotFired as e:
        log(f"no flash for {reading_id}: {e}")
        set_health(state, camera="ok", flash="fail",
                   message="Le flash ne se déclenche pas — vérifier qu'il est allumé et ses piles")
        return interval
    except flashcam.FlashTiming as e:
        log(f"flash timing for {reading_id}: {e}")
        set_health(state, camera="ok", flash="fail", message="Flash mal synchronisé — prévenir l'AQ")
        return interval
    except Exception as e:
        log(f"camera failed for {reading_id}: {type(e).__name__}: {e}")
        set_health(state, camera="fail", message="Caméra : aucune photo — vérifier le câble et la caméra")
        return interval
    state["last_capture"] = measured
    state["last_flash_at"] = iso(now_utc())
    # A photo, flash fired (FlashNotFired / FlashTiming otherwise): both work,
    # even over an empty chute that is not analysed.
    clear_health(state, "camera", "flash")

    # Product in view? Decided on the pixel product share, which needs no
    # reference. The tile coverage against the empty-chute reference failed
    # both ways on 2026-10-23 once the flash was re-aimed: it passed a bare
    # chute (39 product px, read 3909 %) and then, with a fresh reference,
    # held back a line carrying 0.13 product share at 13 % coverage. It now
    # only decides when the share cannot be measured.
    cov = measured.get("coverage")
    prod = measured.get("product")
    line = state.setdefault("line", {})
    thin = False
    if prod is not None:
        if prod < cam_settings["min_product"]:
            line.update(product=False, coverage=cov)
            if not record_all:
                log(f"{reading_id}: product share {prod:.3f} -- not analysed")
                return empty_photo_wait(state, cam_settings)
            log(f"{reading_id}: product share {prod:.3f} -- recorded, no instruction")
            thin = True
    elif cov is not None and cov < cam_settings["min_coverage"]:
        line.update(product=False, coverage=cov)
        if not record_all:
            log(f"{reading_id}: product covers {cov:.0%} of the view -- not analysed")
            return empty_photo_wait(state, cam_settings)
        log(f"{reading_id}: product covers {cov:.0%} -- recorded, no instruction")
        thin = True
    if not thin:
        line.update(product=True, coverage=cov)

    share = measured.get("ambient_share")
    if share is not None and share > AMBIENT_SHARE_WARN:
        log(f"{reading_id}: room light is {share:.0%} of the photo")
        set_health(state, camera="low",
                   message=f"Trop de lumière sous la couverture ({share:.0%}) — vérifier qu'elle est bien en place")
    else:
        set_health(state, camera="ok")
    level = measured.get("flash_level")

    # A burst for a group prompt (Caliban inline_settings.group_size, sent
    # back with every reply): more photos of the same stream a few seconds
    # apart, judged together as one tray-sized sample. A photo that fails, or
    # shows too little product, is left out; the rest still go.
    # Flow-sized (group_target_cover set): after group_size photos it keeps
    # going until the photos' summed product share (flashcam.product_share,
    # pixel by pixel -- not the tile coverage, which saturates at normal flow)
    # reaches the target, up to group_max -- so light flow gets more photos and
    # heavy flow fewer, and every reading is about the same amount of product.
    # A photo whose share cannot be measured ends the extension: the burst
    # then stays at group_size, as before.
    paths, covers = [path], [measured.get("product")]
    n_min = int(state.get("group_size") or 1)
    n_max = max(n_min, int(state.get("group_max") or 0))
    target = float(state.get("group_target_cover") or 0)

    def more_wanted():
        if len(paths) < n_min:
            return True
        if not target or len(paths) >= n_max or any(c is None for c in covers):
            return False
        return sum(covers) < target

    k = 1
    while more_wanted() and k < n_max + 2:
        k += 1
        time.sleep(int(state.get("group_spacing_s") or 12))
        try:
            p, m_k = take_photo(f"{reading_id}-{k}", state)
        except Exception as e:
            log(f"{reading_id}-{k}: burst photo failed: {type(e).__name__}: {e}")
            continue
        # Same rule as the first photo: the product share, else the coverage.
        c_k, p_k = m_k.get("coverage"), m_k.get("product")
        if p_k is not None:
            if p_k < cam_settings["min_product"]:
                log(f"{reading_id}-{k}: product share {p_k:.3f} -- left out of the burst")
                continue
        elif c_k is not None and c_k < cam_settings["min_coverage"]:
            log(f"{reading_id}-{k}: product covers {c_k:.0%} -- left out of the burst")
            continue
        paths.append(p)
        covers.append(m_k.get("product"))
    if target:
        known = [c for c in covers if c is not None]
        log(f"{reading_id}: burst of {len(paths)}, product {sum(known):.2f} (target {target:.2f})")
    state["last_flash_at"] = iso(now_utc())

    # The MEO detector on this Pi (Caliban decides with it when its
    # inline_settings.decider is "yolo"). A few seconds per burst.
    det = detect_burst(paths)
    state["detector"] = dict(detector_status)
    if det:
        p = det["photos"]
        clean = [x["clean"] for x in p if "clean" in x]
        log(f"{reading_id}: detector {sum(x['meo_n'] for x in p)} MEO pieces"
            + (f" ({sum(c['meo_n'] for c in clean)} off the dust)" if clean else "")
            + f", {sum(x['ms'] for x in p) / 1000:.1f} s for {len(p)} photo(s)")

    turns_before = turns_confirmed()
    try:
        reply, error = request_reading(reading_id, paths, covers, det, state,
                                       record_only=("arret" if stopped else "mince" if thin else None)
                                       if record_all else None,
                                       record_all=record_all)
    except requests.RequestException as e:
        log(f"database unreachable for {reading_id}: {type(e).__name__}: {e}")
        set_health(state, network="down",
                   message="Pas de connexion au nuage — lecture non analysée")
        # Sooner than a full interval: the network usually comes back quickly,
        # and every skipped reading is a gap on the screen.
        return min(interval, 60)
    set_health(state, network="ok")

    if error:
        log(f"reading {reading_id} refused: {error}")
        if error.startswith("409"):
            # Too little product to measure (or, with record_all, a reading
            # recorded without an instruction): an empty chute, not a fault.
            state.setdefault("line", {}).update(product=False)
            return idle_wait
        if error.startswith("422"):
            # A black or blank frame. On this rig that is nearly always the
            # flash: batteries flat, or the flash asleep.
            set_health(state, flash="fail", message="Photo noire — flash éteint ou piles vides")
        else:
            set_health(state, message=f"Analyse refusée ({error[:80]})")
        return interval

    judge_flash(state, level)
    if state.get("health", {}).get("flash") == "fail":
        set_health(state, flash="ok")

    # A turn confirmed while this reading was being decided: the decision did
    # not know about it (no settle), so its turn is the same need asked again.
    # 2026-12-01..06: 8 DIMINUER confirmed twice 2-4 s apart this way. Shown
    # (and sent to Ignition) as hold; the next reading starts the settle.
    decided = reply.get("instruction") or ""
    if (decided.startswith("increase") or decided == "decrease") and turns_confirmed() > turns_before:
        log(f"{reading_id}: {decided} decided while a turn was being confirmed -- shown as hold")
        reply = {**reply, "instruction": "hold"}

    taken = now_utc()
    state["reading"] = {
        "id": reading_id,
        "at": iso(taken),
        "band": reply.get("band"),
        "estimate_pct": reply.get("estimate_pct"),
        "instruction": reply.get("instruction"),
        "alert": reply.get("alert"),
        "alert_reason": reply.get("alert_reason"),
        "alert_streak": reply.get("alert_streak"),
        "target": reply.get("target"),
        "photo": path,
        # What the instruction was decided on: the median of the last few
        # readings (Caliban inline_decision), over decision_n of them, and
        # whether that is enough to act on (decision_min).
        "decision_pct": reply.get("decision_pct"),
        "decision_n": reply.get("decision_n"),
        "decision_min": reply.get("decision_min"),
        # Minutes pooled when the detector decides over a window (0: median).
        "decision_window_min": reply.get("decision_window_min") or 0,
        # On the lab ME% scale through Caliban's calibration line, when set;
        # the screen shows this rather than the prompt's band.
        "calibrated_pct": reply.get("calibrated_pct"),
        # How far to turn (whole cm; None: the screen's fixed text), what it
        # was sized on, and seconds left before the photos after a turn count.
        "turn_cm": reply.get("turn_cm"),
        "turn_qt": reply.get("turn_qt"),
        "turn_unit": reply.get("turn_unit") or "cm",
        "turn_basis": reply.get("turn_basis"),
        "settle_left_s": reply.get("settle_left_s") or 0,
        # A turn held by the dryer gate (decide.gate_hold_reason): "arret" or
        # "redemarrage", and seconds since the gate's last opening.
        "gate_hold": reply.get("gate_hold"),
        "gate_quiet_s": reply.get("gate_quiet_s"),
        "gate_restart_hold_s": reply.get("gate_restart_hold_s"),
    }
    state["mode"] = reply.get("mode") or "shadow"
    state["thresholds"] = reply.get("thresholds") or state.get("thresholds")
    # How to take the next reading. An older Caliban sends neither: one photo.
    state["group_size"] = int(reply.get("group_size") or 1)
    state["group_spacing_s"] = int(reply.get("group_spacing_s") or 12)
    state["group_max"] = int(reply.get("group_max") or 0)
    state["group_target_cover"] = float(reply.get("group_target_cover") or 0)
    # The gate pause's settings (gate_says); an answer without the key -- a
    # retry, an older decide.py -- leaves them as they were.
    if "gate_pause" in reply:
        state["gate_pause"] = reply.get("gate_pause")
        if not state["gate_pause"]:
            end_pause(state, state.setdefault("gate", {}), "switched off")
    # An instruction stays on screen until someone confirms it, even after the
    # readings settle back: someone walking past five minutes later still has
    # to see that the destoner was meant to be changed. screen.shown_reading
    # decides when this has expired or been answered.
    instruction = reply.get("instruction") or ""
    if instruction.startswith("increase") or instruction == "decrease":
        state["pending"] = dict(state["reading"])
    elif reply.get("gate_hold"):
        withdraw_pending(state, f"gate hold ({reply.get('gate_hold')})")
    history = state.setdefault("history", [])
    # The trend's dots on the same scale as its decision line and thresholds:
    # calibrated when Caliban calibrates, the raw value otherwise.
    shown_pct = reply.get("calibrated_pct")
    history.append({"id": reading_id, "at": iso(taken),
                    "estimate_pct": shown_pct if shown_pct is not None else reply.get("estimate_pct"),
                    "decision_pct": reply.get("decision_pct"),
                    "decision_n": reply.get("decision_n"),
                    "decision_min": reply.get("decision_min"),
                    "instruction": reply.get("instruction")})
    del history[:-HISTORY_KEEP]
    state["interval_s"] = int(reply.get("next_in_s") or DEFAULT_INTERVAL_S)
    log(f"{reading_id}: {reply.get('band')} -> {reply.get('instruction')} ({state['mode']}) "
        f"coverage {cov} flash {level}")
    return state["interval_s"]


def main():
    # ARIEL_DECIDES stays required although there is no other path now: a Pi
    # whose env file lost it should stop loudly, not look as if it runs.
    if not (decide.DECIDES and decide.DB_URL and INLINE_API_KEY):
        sys.exit("ARIEL_DECIDES=1, ARIEL_RIG_DB_URL and INLINE_API_KEY must all be set.")
    log("inline loop -> decides here" + (f"  (fake photo {FAKE_PHOTO})" if FAKE_PHOTO else ""))

    state = load_state()
    # The shadow tally from before the switch (2026-11-02).
    state.pop("decide_shadow", None)
    # A "low" left in the state file from before FLASH_LOW_WARN was turned off
    # would otherwise stay on the screen until a usable level came in.
    if not FLASH_LOW_WARN and state.get("health", {}).get("flash") == "low":
        set_health(state, flash="ok")
    next_at = now_utc()
    # Whether next_at is a slot on the photo grid (see SLOT_GRACE_S) or just a
    # time to look again (a start, a stop, an error).
    on_grid = False

    while True:
        try:
            now = now_utc()
            if now >= next_at:
                late = (now - next_at).total_seconds()
                if on_grid and late > SLOT_GRACE_S:
                    # A slow reading ran over: skip to the next slot instead of
                    # shooting late, so the photos stay on the grid.
                    interval = max(1, int(state.get("interval_s") or DEFAULT_INTERVAL_S))
                    skipped = 0
                    while (now - next_at).total_seconds() > SLOT_GRACE_S and skipped < 1000:
                        next_at += timedelta(seconds=interval)
                        skipped += 1
                    count_skipped(state, skipped)
                    log(f"reading ran {late:.1f} s past its slot: {skipped} slot(s) skipped")
                    state["next_at"] = iso(next_at)
                else:
                    # From the slot, not from when the previous reading ended,
                    # so the interval is the time between photos and not the
                    # time between them plus a capture.
                    slot = next_at if on_grid else now
                    wait = take_reading(state)
                    # Cam1's row for Ignition (ignition.py): handed to a
                    # background thread, so it never delays the next photo.
                    ignition.offer(state, log)
                    # Always, so a pause (IGNITION_SQL_SERVER commented out)
                    # shows enabled: False instead of the last status before it.
                    state["ignition"] = dict(ignition.status)
                    on_grid = wait != IDLE_RECHECK_S and not idle_wait_now[0]
                    next_at = (slot if on_grid else now_utc()) + timedelta(seconds=wait)
                    state["next_at"] = iso(next_at)
                    save_state(state)
            # Confirmations and the mirror only when they cannot hold up the
            # next photo; right after a reading there is always time.
            if (next_at - now_utc()).total_seconds() > HOUSEKEEPING_S:
                try:
                    forward_acks()
                except Exception as e:
                    # Kept in the file; the next tick tries again.
                    log(f"confirmations not forwarded yet: {type(e).__name__}: {e}")
                mirror_state(state)
        except Exception as e:
            log(f"unexpected error: {type(e).__name__}: {e}")
            traceback.print_exc()
            next_at = now_utc() + timedelta(seconds=60)
            on_grid = False
        # Wake on the slot itself, not on the next tick after it.
        time.sleep(max(0.02, min(TICK_S, (next_at - now_utc()).total_seconds())))


if __name__ == "__main__":
    main()
