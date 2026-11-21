# Inline rig

A camera over the product chute after the destoner, photographing it every
few minutes, and a touchscreen beside the destoner telling the operator what
to do about it. The tray rig in `..` is sampled by hand; this one samples
itself.

| | |
|---|---|
| Pi | `Ariel`, user `ttownshend` |
| Display | Raspberry Pi Touch Display 2, portrait 720×1280, on CAM/DISP 1 |
| Camera | Camera Module 3 (standard) on CAM/DISP 0, under an upturned tote as a light shroud |
| Light | Godox TT520III at 1/128, fired by an NPN transistor (S8050) from GPIO 17 |

**Flash trigger wiring.** GPIO 17 (pin 11) → 1 kΩ → base; emitter → GND
(pin 9) and the flash cable's sleeve; collector → the cable's tip. On the
cable in use, **black is the tip and red the sleeve** -- the reverse of the
usual colours. A PC817 optocoupler was tried first (2026-10-05/06) and fired
the flash only intermittently, two chips, any wiring: driven from a Pi pin it
did not short the flash's trigger hard enough. The transistor fires it every
time. It gives up isolation between Pi and flash, acceptable at this flash's
low trigger voltage. Keep it off the first rows of the breadboard (loose
contacts), and solder it for the line -- push-fit joints do not survive the
destoner's vibration.

**Status (historical, before the Pi decided):** screen, capture loop and the Caliban side are written and tested
against stand-ins. The camera part of the loop is provisional (a plain still,
no flash sync) until the Camera Module 3 and the flash are on the bench, and
every current prompt describes a dish, not a chute -- so readings run in
**trial mode** until a chute prompt exists and has been checked against tray
samples and lab results.

```
 loop.py ── photo ──> decide.py (on the Pi) ── reading + instruction ──┐
    │            │                                                     │
    │            └──> Supabase: photo via rig-upload, row via          │
    │                 ariel_record_reading()                           │
    └── writes ~/inline_state.json <───────────────────────────────────┘
                        │
               screen.py ── localhost:8090 ──> touchscreen
                        │
          operator taps ──> ~/inline_acks.jsonl ── loop.py ──> ariel_record_acks()
```

## Trial mode

`system_config.inline_settings.mode` is `shadow` unless set to `live`. In
shadow every reading is still made and recorded -- including the AUGMENTER run
that would alert AQ -- but the screen shows **MODE ESSAI** with what the rig
would have said, offers nothing to act on, and nothing goes to Teams. Switch to
`live` only once the readings have held up against the tray's and the lab's.

---

## The destoner screen

`screen.py` serves `screen.html` on `127.0.0.1:8090`, and `kiosk.sh` opens it
full-screen. The Pi serves its own screen rather than pointing at SGSC: no
account to log into, nothing to log out of, and it still says something useful
when the network is down. `screen.py`'s docstring has the full reasoning.

It shows the current instruction (same wording and colours as the tray
operator screen), recent readings against the decrease and increase lines (4 % and 6 % since
2026-10-20, from `inline_settings`), the last
photo, and the health of camera, flash and network. A reading older than 15
minutes has its instruction withdrawn.

AUGMENTER and DIMINUER ask the operator to confirm. They say how far to turn
the destoner's handle: DIMINUER (under 4 %) 2 cm clockwise; AUGMENTER 2 cm
anti-clockwise from 6 %, 4 cm from 10 %; 4-6 % no change (`INSTRUCTIONS` in
`screen.html`, thresholds in `handle_cm.sql`). With `adaptive_turns.sql`
(2026-10-23): after a confirmed turn the screen waits 5 minutes ("Réglage en
cours") before counting photos again; an AUGMENTER right after a confirmed one
is sized on what that turn did, in whole cm from 2 to 6 (never more than 10);
after 12 cm in a row, or ME% higher after a turn, it stops asking for turns
and asks for AQ; DIMINUER is not repeated within 15 minutes, nor after 2 in a
row until ME% has been back at 4 % (or 4 hours have passed, or the line has
stopped for 10 minutes or more since) -- turning clockwise does not show in ME%,
and the handle has an end. With `quarter_turns.sql` (from 2026-10-24) the turns
are quarter turns of the crank instead of cm: a quarter turn from 6 %, a half
turn from 10 %, a quarter turn clockwise under 4 %; whole quarters only, never
more than one full turn at a time, two full turns in a row at most. With
`quarter_adaptive.sql` (2026-10-30, instead of `quarter_turns.sql` and
`adaptive_turns.sql`) the turns stay in quarters, never more than a half turn at
a time, with the 5-minute wait, the DIMINUER limits and the sizing above; the
"aviser l'AQ" screen is answered by "AQ avisée", not "Réglage fait", which
restarts the run of turns. `thirty_seconds.sql` (2026-10-30) takes a photo every
30 s from a confirmed turn until its first decision, and every minute otherwise. When the instruction names
a value ("Régler le destoner à 4,2 psi"), the operator sets it by the
destoner's own gauge and confirms; that value then stays in the "Réglage
destoner" bar at the top until the next one, so anyone passing can check the
gauge still agrees. The destoner has a physical gauge only -- nothing reads it
automatically.

### Files

| | |
|---|---|
| `~/inline_state.json` | What the screen shows. Written by `loop.py`; read by `screen.py`. |
| `~/inline_acks.jsonl` | One line per operator confirmation. Written by `screen.py`; recorded by `loop.py` through `ariel_record_acks()`. |
| `~/inline_acks.sent` | How many of those lines the database has confirmed receiving. |
| `~/captures/inline/` | Full-resolution photos. Supabase keeps only a review copy. |

`inline_state.json`, as the screen reads it:

```json
{
  "reading": {
    "id": "IL-20261003-140500",
    "at": "2026-10-03T18:05:00+00:00",
    "band": "8-10%",
    "estimate_pct": 8.9,
    "instruction": "increase_minor",
    "alert": false,
    "target": {"value": 4.2, "unit": "psi"},
    "photo": "/home/ttownshend/captures/inline/IL-20261003-140500.jpg"
  },
  "mode": "shadow",
  "history": [{"at": "...", "estimate_pct": 7.9, "instruction": "hold"}],
  "health": {"camera": "ok", "flash": "low", "network": "ok",
             "message": "Piles du flash faibles — changer les piles"},
  "next_at": "2026-10-03T18:10:00+00:00"
}
```

`instruction` uses the tray screen's keys: `hold`, `decrease`, `increase`,
`increase_minor`, `increase_medium`, `increase_major`. `target` is optional;
without one the confirm button is the plain "Réglage fait". The setting bar
is not part of this file: `screen.py` takes it from the last `set` line in
`~/inline_acks.jsonl`, so it survives restarts.
Health values are `ok`, `low` or anything else for a fault. Write the file
atomically (write a temp file, then rename) so the screen never reads half of
one.

## The capture loop

`loop.py`, as `caliban-inline`: every `interval_min` (`inline_settings`, 5 by
default) it takes a photo, has `decide.py` judge and record it, and writes the
answer into `~/inline_state.json`. Every 5 s it records new confirmations. Camera, flash and network trouble show on the screen's chips.

`take_photo()` is the provisional part: `rpicam-still`, no flash. The real
capture -- a long exposure with the flash fired while every row is exposing --
gets written on the bench. `INLINE_FAKE_PHOTO=/path/to.jpg` sends a fixed file
instead of using the camera, to exercise the whole chain without one.

**Flash batteries** are watched against the empty-chute reference
(`flashcam.py reference`): every photo's bare-chute tiles, picked by colour,
are compared with the same tiles then. ~1.0 is healthy; two readings in a row
under 0.85 show "changer les piles du flash". During a stop the 8-minute
keep-alive is a real flash photo, so a flash that has gone to sleep shows as a
fault before the line restarts, not after. Coverage is corrected for the
measured flash strength, so a tiring flash does not read as product.

## Calibration

Order: **focus**, then settle the flash's diffusion, then **white balance**.
Stop the loop first for all of them (`sudo systemctl stop caliban-inline`):
they need the camera and the flash.

`python3 flashcam.py focus` -- autofocus is off for readings, so every photo
is focused the same; this chooses that fixed position. It takes flash photos
across the lens range (~25 flashes, a minute or two), scores each for
sharpness and saves the best as `lens_position`. Put product, or anything
with fine detail, where the stream will be first. Redo it if the camera's
height over the chute changes.

`python3 flashcam.py daylight` -- **colour, no card needed.** A camera flash is
daylight-coloured (~5600 K), and the camera's own libcamera tuning file holds
the correction its automatic white balance uses for that light; this reads it
and saves it as `colour_gains`. Use this first. On the HQ camera a white card
under the flash proved unusable (2026-10-13): green and blue clipped while red
read ~0, with no aperture setting in between.

`python3 flashcam.py wb` -- white balance **under the flash** from a card, to
refine `daylight` once a proper **grey** card is to hand: hold a white or
grey card under the camera, filling the centre of the view, and it sets
`colour_gains` in `~/inline_camera.json` so the card comes out neutral. Redo
it whenever the camera, the flash, its diffuser or the tote lining changes.
Stop the loop first (`sudo systemctl stop caliban-inline`): both need the
camera and the flash.

**The camera fitted until further notice is the Camera Module 3 Wide NoIR**
(detected as `imx708_wide_noir`). Without an infrared filter, the flash's
infrared tints the photos and white balance only partly corrects it, since
each material reflects infrared differently. Fine for timing, framing,
lighting and building the chute prompt; **not** for calibrating bands. Note
the date it is swapped for the standard Camera Module 3 (SC0872) -- readings
before that date are NoIR readings.

`flashcam.py`'s test capture also prints `clipped_pct`, the share of the frame
blown out in some channel. Keep it to a few percent: add diffusion over the
flash or bounce it off the lined wall if it is higher.

### Record everything (off by default)

With `"record_all": true` in `~/inline_camera.json`, Ariel takes a photo
every interval whatever the motion check says. A photo with too little
product (under `min_product`, or under the detector's 10k px), or one taken
while the line looks stopped, is still recorded: photo, detector pixels and
product share, with `mesures.enregistrement_seul` = `mince` / `peu_px` /
`arret`. It gets no instruction, sends nothing to Ignition, and has
`operator_instruction` and `estimate_pct` null, so it stays out of every
decision and lot estimate. Pool a stretch of them afterwards from
`mesures.yolo` (sum `meo_px` / sum `product_px` x `scale`). A photo with no
product at all is not recorded. Readings with normal flow are unchanged.
Expect about three flash firings a minute through stops. Remove the key, or
set it to false, to go back; it is read on every reading, so no restart is
needed.

### Raw cut-outs for plastic (off by default)

White plastic, wheat and larva gloss all clip to the same white in the photo,
but the raw sensor frame may still hold their colour. With `"raw_crops": true`
in `~/inline_camera.json`, every accepted photo (not the keep-alives) also
saves up to 16 raw cut-outs of 32 px, with the same cut-out of the photo,
around clipped spots that stand out from darker surroundings, to
`~/captures/raw_crops/<photo>.npz`. About 40 KB a photo; saving stops past
2 GB (`raw_crops_max_mb`). The photo, the readings and the flash timing are
unchanged -- the cut-outs are taken after the frame is accepted, and any
error there is logged and skipped.

Switch on, watch a few readings in the log (`journalctl -u caliban-inline -f`:
no "raw crops not saved", no extra flash misses), and switch off by setting it
back to `false` -- the file is read at every capture, no restart needed. Then:

    scp -r ttownshend@172.20.202.99:~/captures/raw_crops <folder>
    python training/amas/raw_headroom.py <folder>

## Where readings are decided

Since 2026-11-02, on the Pi. `decide.py` holds the rules Caliban's
`/inline/readings` used to apply -- the detector's estimate against
`inline_settings`, the window, the wait after a turn, the AUGMENTER/DIMINUER
limits -- and `record()` stores what Caliban stored: each photo's review copy
through SGSC's `rig-upload` function (`inline/<id>[-k].jpg`), then the row in
`vision_band_estimates` with `source = 'inline'` through
`ariel_record_reading()`. A retry with the same id gets the recorded answer.
Confirmations go through `ariel_record_acks()` into `inline_acks`, the screen
mirror through `ariel_set_status()` into `inline_rig_status`.

The Pi logs in as `ariel_rig` (sgsc-app `database/2026-11-01-ariel-rig-role.sql`
and `2026-11-02-ariel-rig-writes.sql`): it reads the inline readings and
settings and writes only through those three functions. It holds no service
key. A stolen login can add readings and confirmations and overwrite Ariel's
own status row, never change or delete a recorded reading, and `rig-upload`
refuses a photo for a reading already recorded.

`decide.py` began as a copy of Caliban's `app/main.py`; the App Service was
stopped 2026-11-09 and deleted that month, `app/` with it, so `decide.py` is
the only source. Replay a rule change over recorded readings before shipping.

`ARIEL_DECIDES=1` and `ARIEL_RIG_DB_URL` are both required in the env file:
without them the loop refuses to start (there is no Caliban to fall back on).

## Setup

**Once, in Supabase:** run `inline_acks.sql` and the `ariel_rig` files above,
set the role's password, and add the Edge Function secret `INLINE_API_KEY`, a
long random string (`python3 -c "import secrets;
print(secrets.token_urlsafe(32))"`). `rig-upload` and `rig-doctor` both read it.

**On the Pi**, once `~/caliban` is cloned (same deploy-key method as the tray
rig, see `../README.md`):

```bash
# The loop's and the doctor's settings -- the same key as the Supabase secret.
sudo apt install -y python3-psycopg2
sudo tee /etc/caliban-inline.env >/dev/null <<'EOF'
ARIEL_RIG_DB_URL=postgresql://ariel_rig.<project>:<password>@<pooler-host>:5432/postgres
ARIEL_DECIDES=1
DOCTOR_URL=https://pzjsxzgojucqaippctjy.supabase.co/functions/v1/rig-doctor
INLINE_API_KEY=paste-the-key-here
EOF
sudo chmod 600 /etc/caliban-inline.env

sudo cp ~/caliban/rig/inline/caliban-inline.service /etc/systemd/system/
sudo cp ~/caliban/rig/inline/caliban-inline-screen.service /etc/systemd/system/
sudo install -m 440 -o root -g root ~/caliban/rig/inline/caliban-inline.sudoers /etc/sudoers.d/caliban-inline
sudo systemctl daemon-reload
sudo systemctl enable --now caliban-inline-screen
# Only once the camera is fitted (or INLINE_FAKE_PHOTO is set in the env file):
sudo systemctl enable --now caliban-inline


chmod +x ~/caliban/rig/inline/kiosk.sh
echo '/usr/bin/lwrespawn /home/ttownshend/caliban/rig/inline/kiosk.sh &' > ~/.config/labwc/autostart
sudo raspi-config nonint do_blanking 1
sudo raspi-config nonint do_boot_behaviour B4
sudo reboot
```

For updates, install `../caliban-rig-update.service` and its timer as on the
tray rig: `update.sh` restarts `caliban-inline` and `caliban-inline-screen`
when they are installed. An open page reloads itself when `screen.html`
changes.

## Diagnostic and repair

`doctor.py`, as `caliban-doctor` on `127.0.0.1:8091`: twelve checks (power,
disk, clock, Wi-Fi, the cloud (Supabase), the key, software version, screen, kiosk, loop,
camera, flash), each with a one-button fix where a button can fix it and a
plain-French instruction where hands are needed. Its own service, standard
library only, so it is up when what it repairs is not. The docstring has the
reasoning.

| Who | Where | How |
|---|---|---|
| Operator at the destoner | the touchscreen | long press (2 s) on the Caméra/Flash/Réseau chips. The screen also hands over to it by itself after a minute of `screen.py` not answering, and `kiosk.sh` opens it if the screen never came up. It returns to the screen on its own once idle. |
| AQ, from a desk | SGSC → *Diagnostic des bancs* (`sgsc-app/rig-diagnostic.html`) | the doctor posts its checks to SGSC's `rig-doctor` function every minute (`DOCTOR_URL`); a button there queues a repair (`device_commands`) that the reply hands back. A repair not picked up within 10 minutes is dropped, never run late. |
| Last resort | Pi Connect shell | `bash ~/caliban/rig/inline/install-doctor.sh` reinstalls every unit and sudo rule, re-enables the updater and kiosk, restarts everything and prints the checks. `python3 ~/caliban/rig/inline/doctor.py check` only prints them. |

Fixes it can run, from either side, and nothing else: restart the loop, the
screen or the browser, restore the kiosk autostart, test the flash (stops the
loop for the shot, restarts it only if it was running), free disk (oldest
captures older than 3 days), reset the checkout to GitHub, roll back to the
last version that ran 30 minutes clean (pausing updates), send the journal,
take a control photo, reboot. Plus, on the touchscreen only, cycle the Wi-Fi.
None changes a setting or a key. `../REMOTE-REPAIR.md` sorts every known
failure of both rigs into fixes-itself / button / desk / site.

**When the network drops.** Both ends notice. On Ariel, the tray rig's
watchdog (`../netwatch.sh`, installed by `install-doctor.sh`) cycles the
Wi-Fi at 5 minutes offline and reboots at 15, and the destoner screen shows a
red "PAS DE CONNEXION depuis…" banner saying what the watchdog has done and
will do -- only while offline. In Supabase, a cron job marks Ariel offline after
10 minutes without a report (`device_status.offline_since`, sgsc-app's
`2026-10-27-device-watch-in-supabase.sql`) and a trigger clears it on the next
one; Teams hears about both only when the rig is live, or when
`inline_settings.offline_alert` is `true`.

Setup, once: run `device_doctor.sql` and `device_offline.sql` in Supabase, deploy Caliban, then on the
Pi `bash ~/caliban/rig/inline/install-doctor.sh`. `update.sh` restarts the
doctor after every pull from then on; the sudo rules are root-owned copies
and only change when that script is run again.

## Getting out of the kiosk

With a USB keyboard, Alt+F4 closes the browser, but `lwrespawn` reopens it. To
stop it for good, comment out the line in `~/.config/labwc/autostart` (Pi
Connect shell or SSH) and reboot.

## Ignition (Cam1)

Since 2026-11-13 the loop also writes Ariel's requests to the destoner into the
plant's `dbo.CameraEntries` (columns and rules: `ignition_camera_entries.sql`,
writer: `ignition.py`). Ignition reads it as Cam1. Shadow for now: Ignition
records, the fan is not moved, and the operator's screen is unchanged. To turn
it on, add the server's details to `/etc/caliban-inline.env` (the same names as
sgsc-app's Ignition bridge) and restart:

```bash
sudo apt install -y python3-pymssql   # or: sudo pip3 install --break-system-packages pymssql
sudo tee -a /etc/caliban-inline.env >/dev/null <<'EOF'
IGNITION_SQL_SERVER=dru-svr-sql-p01.sanimax.int
IGNITION_SQL_DATABASE=<database>
IGNITION_SQL_USER=CameraUser
IGNITION_SQL_PASSWORD=<password>
EOF
sudo systemctl restart caliban-inline
journalctl -u caliban-inline -f | grep ignition
```

Without `IGNITION_SQL_SERVER` nothing is written. A failure never holds up a
reading: it is logged once (`ignition: row not written: ...`) and kept in the
state file under `ignition`.

**When Ignition starts answering**, one more line in the env file, then
`sudo systemctl restart caliban-inline`:

| `IGNITION_CONFIRMS=` | What Ariel does with Ignition's answers |
|---|---|
| *(absent)* | Nothing; doesn't read them. The shadow run. |
| `log` | Reads and logs each one (`ignition: answered ...`), nothing else. For checking Ignition's side. |
| `1` | Also counts each fan move as a confirmation, exactly like a tap on the screen: the settle time starts, the screen shows « Ventilateur ajusté par Ignition », and it is recorded in Supabase. |

A move is an applied step (`AppliedStep` +1/-1), or a Hz change nobody asked
for (`HzBefore` differs from the last answer's `HzAfter`: by hand, or a
start-up setpoint). A refusal (`AppliedStep` 0) is logged only. Set it back to
`log` (or remove the line) and restart to go back to the operator alone.
Operators should not also turn/confirm on the screen while it is `1`.

## Checking it from a laptop

```bash
ssh ttownshend@Ariel.local 'curl -s localhost:8090/state'
journalctl -u caliban-inline -f             # on the Pi: every reading, every forward
journalctl -u caliban-inline-screen -f      # confirmations as they are tapped
```
