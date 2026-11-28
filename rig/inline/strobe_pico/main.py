# LED strobe timer for Ariel -- MicroPython on a Raspberry Pi Pico.
# Build sheet: ../led_strobe.md
#
# The Pi raises GPIO 17 (wired to GP15) for its usual ~20 ms; on the rising
# edge the PIO raises GP16 (to the gate driver) for exactly `width` us, to the
# microsecond, whatever Python or the Pi are doing. One pulse per edge.
#
# Commands over USB serial, one per line:
#   status          width, firings counted, last measured current
#   width N         pulse width in us (5..MAX_US), kept across power cycles
#   test            one pulse now, and measure its current at mid-pulse
#   burst N         N test pulses, one every 2 s (soak), current at start and end
# Answers are one line each, starting "ok" or "err".

import sys
import time

import rp2
import select
from machine import ADC, Pin

TRIG_IN = 15
GATE_OUT = 16
SENSE_ADC = 26               # ADC0, across R2 through the divider
SENSE_OHMS = 0.82            # R2
DIVIDER = (10_000 + 3_300) / 3_300
WIDTH_FILE = "width.txt"
DEFAULT_US = 100
# The coupling capacitor (C7/R5) cuts any pulse off after ~250-300 us anyway;
# this keeps the firmware inside what the hardware passes cleanly.
MAX_US = 250


@rp2.asm_pio(set_init=rp2.PIO.OUT_LOW)
def strobe():
    pull(block)              # width - 2, loaded once
    mov(y, osr)
    wrap_target()
    wait(1, pin, 0)          # Pi's trigger edge
    mov(x, y)
    set(pins, 1)
    label("on")
    jmp(x_dec, "on")         # y + 1 cycles of 1 us
    set(pins, 0)             # high for y + 2 cycles = width
    wait(0, pin, 0)          # one pulse per trigger, however long it is held
    wrap()


trig = Pin(TRIG_IN, Pin.IN, Pin.PULL_DOWN)
adc = ADC(SENSE_ADC)
sm = rp2.StateMachine(0)
fires = 0
last_amps = None


def counted(_pin):
    global fires
    fires += 1


trig.irq(counted, Pin.IRQ_RISING)


def load_width():
    try:
        with open(WIDTH_FILE) as f:
            return clamp(int(f.read().strip()))
    except (OSError, ValueError):
        return DEFAULT_US


def clamp(us):
    return max(5, min(MAX_US, us))


def start(us):
    sm.active(0)
    sm.init(strobe, freq=1_000_000, set_base=Pin(GATE_OUT), in_base=trig)
    sm.put(us - 2)
    sm.active(1)


def amps(raw):
    return raw / 65535 * 3.3 * DIVIDER / SENSE_OHMS


def test_pulse(us):
    """One pulse from here rather than from the Pi, its current read at
    mid-pulse. Software-timed (a few us of jitter), which is fine for a test."""
    global last_amps
    sm.active(0)             # paused at its wait; x/y and the pin stay its own
    sm.exec("set(pins, 1)")
    t0 = time.ticks_us()
    time.sleep_us(us // 2)
    raw = adc.read_u16()
    while time.ticks_diff(time.ticks_us(), t0) < us:
        pass
    sm.exec("set(pins, 0)")
    sm.active(1)
    last_amps = amps(raw)
    return last_amps


def reply(line):
    sys.stdout.write(line + "\n")


def handle(line, width):
    parts = line.split()
    if not parts:
        return width
    cmd, args = parts[0], parts[1:]
    try:
        if cmd == "status":
            a = "-" if last_amps is None else "%.2f" % last_amps
            reply("ok width=%d fires=%d amps=%s" % (width, fires, a))
        elif cmd == "width" and args:
            us = int(args[0])
            if us != clamp(us):
                reply("err width must be 5..%d" % MAX_US)
                return width
            with open(WIDTH_FILE, "w") as f:
                f.write(str(us))
            start(us)
            reply("ok width=%d" % us)
            return us
        elif cmd == "test":
            reply("ok amps=%.2f width=%d" % (test_pulse(width), width))
        elif cmd == "burst" and args:
            n = max(1, min(10_000, int(args[0])))
            first = test_pulse(width)
            for _ in range(n - 1):
                time.sleep(2)
                test_pulse(width)
            reply("ok n=%d first_amps=%.2f last_amps=%.2f" % (n, first, last_amps))
        else:
            reply("err unknown: " + line[:40])
    except Exception as e:
        reply("err %s: %s" % (type(e).__name__, e))
    return width


def main():
    width = load_width()
    start(width)
    reply("ok strobe ready width=%d" % width)
    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)
    buf = ""
    while True:
        if poll.poll(200):
            ch = sys.stdin.read(1)
            if ch in "\r\n":
                width = handle(buf.strip(), width)
                buf = ""
            else:
                buf += ch


main()
