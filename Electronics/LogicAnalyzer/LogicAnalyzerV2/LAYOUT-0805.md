# Layout changes for 0805 passives

`main.stanza` now:

- Asks for 0805 parts for all 12 decoupling caps and both trigger pull-down resistors (`passive-case`).
- Makes the board 55.5 × 71.0 mm (was 55.5 × 65.0) and resizes the GND pours to match.

Part positions are stored in JITX's layout (`designs/jitx-design/design-info/physical-layout.design`), not in code. Move the parts below by hand in the JITX board view.

Coordinates are JITX board coordinates: origin at board center, +Y toward J1. To convert to KiCad coordinates, use KiCad X = JITX X + 139.5 and KiCad Y = 108.0 − JITX Y.

## Why these numbers

- A level shifter's keep-out outline (courtyard) is 5.27 mm long along the column. An 0805 cap's courtyard is about 3.4 × 2.0 mm.
- The old spacing of 7.36 mm left only about 2.1 mm between shifter outlines.
- New spacing: **8.5 mm**. That leaves about 3.2 mm, enough for an 0805 cap plus about 0.6 mm on each side for ground vias.
- The column stays centered on Y = −4.825, the same center as before, so it still lines up with J2.
- The column grows by 5.7 mm, so the board grows 3 mm at each end. Parts near the ends move 3 mm outward.

## Level shifters (X = −10.09, keep current rotation)

| Ref | Old Y | New Y | Caps (left / right) |
|-----|-------|-------|---------------------|
| U1 | 13.58 | 16.425 | C1 / C7 |
| U4 | 6.22 | 7.925 | C4 / C10 |
| U6 | −1.14 | −0.575 | C6 / C12 |
| U5 | −8.51 | −9.075 | C5 / C11 |
| U3 | −15.87 | −17.575 | C3 / C9 |
| U2 | −23.23 | −26.075 | C2 / C8 (U2 was at X = −9.99; align it to −10.09) |

## Decoupling caps (0805)

Each pair stays on the J1 side of its shifter, as it is now:

- Y = shifter Y + 4.25
- Left cap X = −11.89, right cap X = −8.29
- Keep current rotation: long side along X. Left caps are at 270°, right caps at 90°.

| Shifter | Cap Y |
|---------|-------|
| U1 | 20.675 |
| U4 | 12.175 |
| U6 | 3.675 |
| U5 | −4.825 |
| U3 | −13.325 |
| U2 | −21.825 |

Put each cap's GND via right at its ground pad, and keep the trace to VCCA/VCCB short. Most of a decoupling cap's inductance comes from its connection, not from the cap itself.

## Parts near the ends of the board

| Part | Old Y | New Y |
|------|-------|-------|
| J1 | 27.45 | 30.45 |
| S1 | 24.72 | 27.72 |
| D1 | 27.20 | 30.20 |
| R1 (0805 now) | 23.55 | 26.55 |
| R2 (0805 now) | 25.07 | 28.07 |
| J3 | −33.02 | −36.02 (it overhangs the board edge on purpose, as before) |

U7 (Pico) and J2 don't move.

Added in KiCad only (not in JITX):

- The top mounting hole moves from KiCad (121, 80) to (121, 77).
- The two bottom mounting holes move from Y 136.5 to 139.5.

## After placing

1. Re-route all 48 data lines. The `data-line` trace settings and 50 ps skew limits in `main.stanza` still apply. Re-tune lengths until the timing checks pass.
2. Re-route the cap and resistor connections.
3. Re-export to KiCad and run DRC.
4. Regenerate the BOM and pick-and-place file (CPL). The 0402 LCSC numbers in `designs/jitx-design/kicad/custom/BOM.csv` and `CPL.csv` (C344190, C60491, C409707) need replacing with the 0805 parts JITX picks.
