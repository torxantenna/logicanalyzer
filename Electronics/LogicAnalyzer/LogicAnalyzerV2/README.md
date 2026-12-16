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

S1 is a SHOU HAN SK13D07VG5 slide switch (LCSC C393948), which is the part on
the built boards. Its footprint and 3D model still carry the name of the
originally chosen G-Switch SK-13D01-G030, which uses the same footprint.

## Design rules

- **Net classes:** the `DataIn` (`/DIN*`) and `DataOut` (`/DOUT*`) classes use
  0.13 mm tracks with 0.15 mm clearance. JITX specified 0.1 mm, but the 0.15 mm
  board minimum always overrode it. Everything else is `Default`: 0.13 mm tracks,
  0.15 mm clearance, 0.6/0.3 mm vias.
- **Channel timing:** run `scripts/check_channel_skew.py` (needs KiCad 8+ for
  `kicad-cli`). For each of the 24 channels it adds the DIN track (J2 → shifter)
  and the DOUT track (shifter → Pico), using lengths measured by KiCad, and checks
  that every channel is within ±50 ps of the middle of the group, i.e. a spread of
  at most 100 ps at 0.19 mm/ps. Change the budget with `--budget-ps`. KiCad's
  rule language can't add two nets' lengths, so this isn't a DRC rule.

  This takes the place of the JITX `timing-difference` constraints, which limited
  DIN and DOUT separately, each line within 50 ps of DIN13 or DOUT13.

  For scale, at 400 MS/s a sample is 2.5 ns. The TXU0104 datasheet (SCES937B)
  allows up to 3 ns output skew between channels of one chip for 5 V → 3.3 V, and
  0.5–10 ns propagation delay, with no limit on the difference between chips.

### Not carried over from JITX

KiCad has no equivalent for these, so they were dropped:

- The data-line insertion-loss figure (0.008 dB/mm at 1 GHz).
- Per-net voltage properties (VREF, EXT_VREF and 5 V at 5.0 V; 3.3 V nets at
  3.3 V, all ±5%).
- The OCDB design checks that used them.

## History

The board was first described in JITX (Stanza code), then placed and routed by
hand in JITX's board editor, and exported to KiCad. KiCad was only used for
finishing touches: mounting holes, logo, and small track fixes. In December 2026 the JITX sources were removed and
the KiCad project became the only source of truth. The old JITX code is still
in the git history, before the commit that removed it.
