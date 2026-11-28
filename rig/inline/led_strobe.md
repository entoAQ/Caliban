# LED strobe for Ariel -- build sheet (prototype)

A replacement for the TT520III speedlite, whose first unit died on 2026-11-13
after ~30,000 firings in five weeks. One high-power white COB LED, overdriven
for ~100 us once every 20 s, from a capacitor bank, switched by a MOSFET whose
pulse is timed by a Raspberry Pi Pico. Everything runs at 54 V or below
(touch-safe; the speedlite has ~300 V inside).

Status: **design, not built.** Values marked *(bench)* are set on the bench,
not trusted from paper.

## What it has to do

| | |
|---|---|
| Lit area | ~20 x 20 cm at ~40 cm |
| Product speed | ~1.5 m/s entering the frame (12 cm drop) to ~2.5 m/s leaving |
| Pulse | 100 us (~1-2 px of blur at ~0.14 mm/px); 150 us if more light is needed |
| Rate | one every 20 s, ~4,000 a day; average power ~3 mW, so no heat to speak of |
| Light | the speedlite at 1/128 gives roughly 50-150 lux*s; aim for >= 15 lux*s (camera gain <= ~7) |

## Circuit

```
                F1 1 A
 54 V supply (+)──o o──[R1 47 Ω 5 W]──┬──────────────┬─────────┐
                                      │              │         │
                              C1-C3 3 x 2200 µF   C4 2.2 µF   LED  CXB3590 36 V
                              63 V low-ESR        100 V film   │  (anode at top)
                                      │              │         │
                                      │              │         D  Q1 IRL540N
                                      │              │   G ────┤
                                      │              │         S
                                      │              │         │
                                      │              │      R2 0.82 Ω 5 W  ← sets the current
 54 V supply (−)──────────────────────┴──────────────┴─────────┴── STAR GROUND (at R2)

 Gate drive
 54 V ──[R3 6.8 kΩ 1 W]──┬── 10 V rail (D2 10 V 1 W zener to ground, C5 100 µF + C6 1 µF)
                         └── U1 TC4427 VDD
 Pico GP16 ──C7 100 nF──┬── U1 input A          U1 output A ──[R4 10 Ω]── Q1 gate
                        ├── R5 10 kΩ to ground                   R6 10 kΩ gate to ground
                        └── D3 1N4148, anode at ground (clamps the negative swing)

 Pico: GP15 ← Pi GPIO 17 (through 1 kΩ), GP26/ADC0 ← R2's top through 10 kΩ / 3.3 kΩ divider,
       GND ← star ground, USB → the Pi (power + serial).
```

How it works:
- **R1 + C1-C4.** The 54 V supply trickle-charges the capacitors through R1
  (time constant ~0.3 s, plenty for one pulse every 20 s). Each pulse takes
  ~0.05 J out of ~9 J stored, a droop of ~0.2 V, so every pulse is the same.
  The supply never sees the 8 A, only ~1 A for a moment.
- **Q1 + R2: the current is set by R2, not by the LED.** The gate is driven to
  a fixed 10 V, so the source can only rise until Vgs falls to what Q1 needs
  to pass the current: I ≈ (10 V − Vgs) / R2, about (10 − 3.3) / 0.82 ≈ 8 A
  *(bench)*. The LED's forward voltage (36-45 V, varies from part to part and
  with temperature) drops out of it, as long as the supply has headroom:
  54 V ≥ LED Vf (~45 V at 8 A) + I x R2 (~6.7 V, the same whatever R2 is) + ~1 V
  for Q1. Tight on paper: the bench decides (step 4).
- **C7/R5: a stuck trigger cannot hold the LED on.** The Pico's output reaches
  the gate driver through a capacitor. A pulse up to ~250 us passes; if GP16
  stays high (firmware hang, a bad flash of the Pico), the driver input decays
  below its threshold within ~0.3 ms and Q1 turns off by itself.
- **R1: a shorted MOSFET cannot burn the LED either.** With Q1 failed short,
  the LED gets (54 − 45) / 47 ≈ 0.2 A continuous, far under its 3.6 A rating.
- **The Pico** turns the Pi's GPIO 17 edge into a pulse of exactly the set
  width (PIO, 1 us steps, ~1 us latency), counts firings, and can measure the
  pulse current through ADC0 as a self-test (`strobe_pico/main.py`).

## Parts

Indicative; check stock at Digi-Key Canada / Mouser.

| Ref | Part | Notes | ~CAD |
|---|---|---|---|
| LED | Cree XLamp **CXB3590, 36 V class**, 5000 K, CRI 80 | 3.6 A DC max; ~39 V at 2.4 A. CRI 90 bins give ~15 % less light. | 35-50 |
| | COB holder + ~60° reflector made for the CXB3590 | Ideal/TE holders; Ledil or Gaggione reflectors | 15-25 |
| | Aluminium plate heatsink ~100 x 100 x 5 mm, thermal paste | Average heat is milliwatts; it is there for test fires | 10 |
| PSU | Mean Well **HDR-60-48** (DIN rail, 48 V, adjustable 43-55 V) | Set to ~54 V *(bench)*; its trimmer is the headroom knob | 40 |
| F1 | 1 A slow fuse + holder | | 5 |
| R1 | 47 Ω 5 W | | 2 |
| C1-C3 | 2200 µF 63 V low-ESR electrolytic (e.g. Panasonic FC/FR) | | 15 |
| C4 | 2.2 µF 100 V film | Right at the LED/Q1, short leads | 2 |
| Q1 | **IRL540N** (100 V, 36 A, TO-220) | Logic-level, driven at 10 V | 3 |
| R2 | 0.82 Ω 5 W, non-inductive (metal film / thick film, not wirewound) | Sets the current *(bench)*; 1.0 Ω for ~6.7 A | 3 |
| U1 | **TC4427** gate driver, DIP-8 | Hand-solderable | 3 |
| D2, R3, C5, C6 | 10 V 1 W zener (1N4740A), 6.8 kΩ 1 W, 100 µF 25 V, 1 µF ceramic | 10 V for the driver from the 54 V rail | 3 |
| C7, R5, D3 | 100 nF ceramic, 10 kΩ, 1N4148 | The stuck-trigger cut-off | 1 |
| R4, R6 | 10 Ω, 10 kΩ | Gate | 1 |
| | 10 kΩ + 3.3 kΩ divider | ADC0 sees ~2 V at 8 A | 1 |
| Pico | Raspberry Pi Pico (plain, not W) + USB cable | | 10 |
| | IP65 box with a clear window, cable glands, perfboard, 1.5 mm² wire for the pulse loop | | 40-60 |
| | **Total** | | **~190-250** |

## Building it

1. **Keep the pulse loop small.** C1-C4 → LED → Q1 → R2 → back to C1-C4: short,
   thick (1.5 mm²) wires, laid side by side. At 8 A in 1 us edges, a long loop
   rings and slows the edge. C4 sits right across this loop.
2. **One ground point.** The heavy return goes to the star at R2's bottom; the
   Pico, the driver and the divider connect to that point by their own thin
   wire. The pulse current must never return through the USB cable to the Pi.
3. **Solder everything.** No breadboard or push-fit joints: the destoner's
   vibration loosens them (README, flash trigger wiring).
4. **The LED on its holder and plate**, reflector on, behind the box window.
   The window keeps dust off the reflector; wipe it as you would the camera.

## Bench bring-up

Nothing on the line until all of these pass. A scope helps but is not needed:
the Pico reads the pulse current itself (`current` in the firmware).

1. **Firmware.** Flash MicroPython on the Pico, copy `strobe_pico/main.py`.
   Over USB serial (Thonny, or `mpremote`): `status` → `width=100 fires=0`.
2. **Without the LED supply**: touch GP15 to 3.3 V for a moment → `status`
   says `fires=1`. (Pulses are too short for a multimeter; the current
   reading in step 4 is the real check.)
3. **LED supply at 43 V** (the HDR-60-48's minimum, below the LED's forward
   voltage at any useful current). `test` → `current` near 0, LED at most a
   faint blink. Confirms nothing conducts that should not.
4. **Raise the supply 1 V at a time**, `test` at each step. The current rises
   then flattens near ~8 A as R2 takes over. Stop at the first voltage where
   it has flattened, then add 1-2 V of headroom. If it is still rising at 55 V,
   use R2 = 1.0 Ω: ~6.7 A, and the LED needs less voltage at less current.
5. **Stuck-trigger check.** The firmware refuses widths over 250 us, so do it
   by hand: Ctrl-C in the Pico's REPL, then `Pin(16, Pin.OUT).value(1)` and
   leave it high. The LED must flash once briefly, not stay on. Reset the
   Pico afterwards.
6. **Light.** On the bench rig, same camera, same distance (40 cm), gain 1:
   one photo of a grey card with the speedlite at 1/128, one with the LED at
   100 us. Ratio of the means = how much camera gain the LED needs.
7. **Soak.** 1,000 test fires (`burst 1000`, one every 2 s), current noted at
   start and end. Must match within a few percent.

## On the line, alongside the speedlite (A/B)

Software to come once the bench passes (`flashcam.py`: an LED mode on a second
GPIO, e.g. GPIO 27 to the Pico, so the loop can alternate speedlite and LED
photos of the same product; no keep-alives in LED mode; gain from step 6).
Then compare over a few lots: sharpness, noise, colour, detector ME% against
the lab, and the Pico's current each day (dimming LED = falling light at the
same current, read from the photos of the bare chute).
