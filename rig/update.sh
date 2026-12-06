#!/usr/bin/env bash
#
# Pull the latest rig code and restart the poller.
#
# This exists because the alternative -- copying files across one at a time --
# has already cost an evening. A capture.py that predated poller.py's
# expectations sat on the Pi looking perfectly normal, and the failure surfaced
# as a TypeError inside the poller rather than as "your files disagree". Files
# arriving individually can disagree; a commit cannot.
#
# Run by hand on the Pi:
#     ~/caliban/rig/update.sh
#
# and every few minutes by caliban-rig-update.timer, which is why the two
# behaviours below matter more than they would for a script only ever typed:
#
#   It restarts only when the pull actually changed something. Restarting
#   unconditionally every five minutes would interrupt captures forever, for
#   nothing. It also stops the hand-run case from killing the camera out from
#   under someone in the middle of bench work.
#
#   It defers entirely while a capture is in flight. Pulling but not
#   restarting would leave files on disk that disagree with the running
#   process -- exactly the hazard git deployment was adopted to remove -- so
#   the whole update waits for the next cycle instead.

set -euo pipefail

cd "$(dirname "$0")"

BUSY_FILE="${HOME}/.caliban-rig-busy"

# Set by the inline rig's doctor when it rolls back to the last version that
# ran clean (inline/doctor.py, rollback_code): pulling now would bring the bad
# version straight back. Cleared by the doctor's update_code once the fix is
# on GitHub.
if [ -f "${HOME}/.caliban-update-paused" ]; then
    echo "Updates paused after a rollback -- not pulling."
    exit 0
fi

# A stale busy file, left by a poller that was killed mid-capture, must not
# block updates forever. Captures take seconds; anything older than this is a
# leftover rather than work in progress.
BUSY_STALE_SECONDS=180

if [ -f "$BUSY_FILE" ]; then
    age=$(( $(date +%s) - $(stat -c %Y "$BUSY_FILE") ))
    if [ "$age" -lt "$BUSY_STALE_SECONDS" ]; then
        echo "Capture in progress (${age}s) -- deferring update."
        exit 0
    fi
    echo "Ignoring a stale busy file (${age}s old)."
fi

before=$(git rev-parse HEAD)

# --ff-only rather than a plain pull: the Pi is a consumer of this repo, never
# an author. If it somehow has local commits, that is a situation to look at
# rather than to resolve automatically with a merge nobody will ever read.
git pull --ff-only --quiet

after=$(git rev-parse HEAD)

if [ "$before" = "$after" ]; then
    echo "Already up to date at ${after:0:7}."
    exit 0
fi

echo "Updated ${before:0:7} -> ${after:0:7}:"
git --no-pager log --oneline "$before..$after"

# Every restart below is tried, whatever happened to the one before. Under
# set -e, `systemctl status` (exit 3 for a unit not running -- a loop stopped
# on purpose, which try-restart rightly leaves stopped) or one refused restart
# ended the script there, and the screen and doctor kept the old code for
# good: the next run had nothing new to pull (2026-12-06 review).
failed=""
restart() {   # restart|try-restart unit
    if ! sudo systemctl "$1" "$2"; then
        failed="$failed $2"
    fi
    echo
    systemctl --no-pager --lines=0 status "$2" || true
}

# Only restart if the service is actually installed, so this stays useful
# during setup and on any second Pi that is only being used interactively.
if systemctl list-unit-files caliban-rig.service >/dev/null 2>&1; then
    restart restart caliban-rig
fi

# The inline rig's capture loop (inline/loop.py). No busy-file deferral as for
# the tray poller: nobody is standing at a bench waiting on this photo. A
# restart mid-reading costs that one reading, and the loop takes the next at
# once on startup.
#
# try-restart, not restart: restart also STARTS a stopped service, and the
# loop is stopped on purpose while the camera or flash is being worked on --
# an update must not switch it back on underneath someone (2026-10-05: it
# did, and the bench test hit "GPIO busy").
if systemctl list-unit-files caliban-inline.service >/dev/null 2>&1; then
    restart try-restart caliban-inline
fi

# The inline rig's destoner screen (inline/). screen.html is re-read on every
# request and the open page reloads itself when it changes, so this restart is
# only for screen.py -- but restarting costs the display a few seconds of
# "Écran en redémarrage", which is cheaper than reasoning about which file moved.
if systemctl list-unit-files caliban-inline-screen.service >/dev/null 2>&1; then
    restart try-restart caliban-inline-screen
fi

# The inline rig's diagnostic (inline/doctor.py). Restarted last, so a doctor
# that comes back broken has not stopped the two services above from updating.
if systemctl list-unit-files caliban-doctor.service >/dev/null 2>&1; then
    restart try-restart caliban-doctor
fi

if [ -n "$failed" ]; then
    echo "Restart failed for:$failed -- the new code is on disk, the old one may still run there."
    exit 1
fi
