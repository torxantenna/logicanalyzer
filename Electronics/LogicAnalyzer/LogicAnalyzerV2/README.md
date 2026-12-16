# LogicAnalyzer V2 board

A 24-channel front end for the Raspberry Pi Pico logic analyzer: six TI TXU0104
level shifters translate the probe inputs (selectable reference voltage) to the
Pico's 3.3 V GPIOs. The board also carries a 2×16 input header and trigger-chaining
connectors. 4-layer, 55.5 × 65 mm, built on the JLCPCB JLC2313 stackup.

This is a KiCad 8 project. Open `LogicAnalyzerV2.kicad_pro` in KiCad 8 or newer.

## Layout

| Path | Contents |
| --- | --- |
| `LogicAnalyzerV2.kicad_pro` / `.kicad_sch` / `.kicad_pcb` | Project, schematic and board |
| `LogicAnalyzerV2.kicad_dru` | Custom design rules (data-line length skew) |
| `LogicAnalyzerV2.kicad_sym` | Project symbol library (`LogicAnalyzerV2:`) |
| `LogicAnalyzerV2.pretty/` | Project footprint library (`LogicAnalyzerV2:`) |
| `3d-models/` | STEP models referenced by the footprints |
| `custom/` | Logo artwork and footprints (`Logo.pretty`), footprint scaling script, board STEP export |
| `output/` | Fabrication files as last sent out: Gerbers, drill files, BOM and placement (CPL) |

The mounting holes come from KiCad's standard `MountingHole` library. Everything
else is bundled with the project.

## Design rules

- **Net classes:** the `DataIn` (`/DIN*`) and `DataOut` (`/DOUT*`) classes use
  0.13 mm tracks with 0.1 mm clearance. Everything else is `Default`: 0.13 mm
  tracks, 0.15 mm clearance, 0.6/0.3 mm vias.
- **Length skew:** within each data group, track lengths must match to within
  9.5 mm. That is 50 ps at the 0.19 mm/ps propagation velocity assumed for the
  data lines. See `LogicAnalyzerV2.kicad_dru`.

## History

The board was first described in JITX (Stanza code), exported to KiCad, and
finished by hand in KiCad. In December 2026 the JITX sources were removed and
the KiCad project became the only source of truth. The old JITX code is still
in the git history, before the commit that removed it.
