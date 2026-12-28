# LogicAnalyzer V2 board

A 24-channel front end for the Raspberry Pi Pico logic analyzer: six TI TXU0104
level shifters translate the probe inputs (selectable reference voltage) to the
Pico's 3.3 V GPIOs. The board also carries a 2×16 input header and trigger-chaining
connectors. 4-layer, 55.5 × 65 mm, built on the JLCPCB JLC2313 stackup.

This is a KiCad 11 project. Open `LogicAnalyzerV2.kicad_pro` in KiCad 11 or newer.
KiCad 8 can't read it. For KiCad 9 or 10, export a copy with
`kicad-cli project downgrade --target 10.0 -o <folder> LogicAnalyzerV2.kicad_pro`.

## Layout

| Path | Contents |
| --- | --- |
| `LogicAnalyzerV2.kicad_pro` / `.kicad_sch` / `.kicad_pcb` | Project, schematic and board |
| `LogicAnalyzerV2.kicad_dru` | Custom design rules (data-line length skew) |
| `LogicAnalyzerV2.kicad_sym` | Project symbol library (`LogicAnalyzerV2:`) |
| `LogicAnalyzerV2.pretty/` | Project footprint library (`LogicAnalyzerV2:`) |
| `3d-models/` | STEP models referenced by the footprints |
| `custom/` | Logo artwork and footprints (`Logo.pretty`), footprint scaling script, board STEP export |
| `output/` | Fabrication files for the current board: Gerbers, drill files, BOM and placement (CPL). See [Ordering from JLCPCB](#ordering-from-jlcpcb) |
| `scripts/` | `check_channel_skew.py` and `compare_kicad_versions.py` (see below) |
| `generator/` | Builds the board through the KiCad 11 API (see [Generating the board](#generating-the-board)) |

The mounting holes come from KiCad's standard `MountingHole` library. Everything
else is bundled with the project.

With Protel filename extensions, KiCad 9 and later name the inner copper layers
`.g1` (In1) and `.g2` (In2); KiCad 8 used `.g2` and `.g3`. Check that the fab
reads the layer order correctly.

S1 is a SHOU HAN SK13D07VG5 slide switch (LCSC C393948), which is the part on
the built boards. Its footprint and 3D model still carry the name of the
originally chosen G-Switch SK-13D01-G030, which uses the same footprint.

## Ordering from JLCPCB

`output/BOM_JLCPCB.csv` and `output/CPL.csv` are set up for JLCPCB's cheapest assembly,
Economic PCBA, top side only:

- C1–C12 (C49678), D1 (C81598) and R1 (C149504) are Basic parts. The level shifters
  U1–U6 (C2938871) are Extended parts, which have a loading fee. Check R2 (C17828) in
  JLCPCB's parts library before ordering: its class wasn't confirmed.
- The Pico (U7) and the through-hole parts (J1, J2, J3, S1) are left out of both files and
  soldered by hand. JLCPCB only assembles the Pico with Standard PCBA.
- `output/Gerber_Files.zip` leaves out In1 and In2. They have no tracks or zones, only the
  pads of vias and through-hole parts, so the board can be made with 2 layers.

## Assembling by hand

C1–C12, R1 and R2 are 0805, on KiCad's hand-soldering footprints, whose longer pads leave
room for the iron. The hardest parts are the level shifters U1–U6 (TSSOP-14, 0.65 mm
pitch).

- Solder the shifters first, while the space around them is empty, then the 0805 parts
  and D1, then the through-hole parts and the Pico.
- Pin 1 of each shifter is at the dot, at the notched end. D1's band goes at the closed end of
  its outline. C1–C12, R1 and R2 can go in either way round.

## Design rules

- **Net classes:** the `DataIn` (`/DIN*`) and `DataOut` (`/DOUT*`) classes use
  0.13 mm tracks with 0.15 mm clearance. JITX specified 0.1 mm, but the 0.15 mm
  board minimum always overrode it. Everything else is `Default`: 0.13 mm tracks,
  0.15 mm clearance, 0.6/0.3 mm vias.
- **Ground pours:** at least 0.15 mm wide everywhere, so no ground depends on slivers the
  fab may not be able to make. KiCad removes pour that isn't connected to anything, so the
  larger pockets between data lines each have a via that joins them to the ground on the
  other side. Pockets with no room for a via stay empty.
- **Channel timing:** run `scripts/check_channel_skew.py` (needs `kicad-cli`
  from KiCad 11). For each of the 24 channels it adds the DIN track (J2 → shifter)
  and the DOUT track (shifter → Pico), using lengths measured by KiCad, and checks
  that every channel is within ±50 ps of the middle of the group, i.e. a spread of
  at most 100 ps at 0.19 mm/ps. Change the budget with `--budget-ps`. KiCad's
  rule language can't add two nets' lengths, so this isn't a DRC rule.

  This takes the place of the JITX `timing-difference` constraints, which limited
  DIN and DOUT separately, each line within 50 ps of DIN13 or DOUT13.

  For scale, at 400 MS/s a sample is 2.5 ns. The TXU0104 datasheet (SCES937B)
  allows up to 3 ns output skew between channels of one chip for 5 V → 3.3 V, and
  0.5–10 ns propagation delay, with no limit on the difference between chips.
- **ERC:** the symbol pins have electrical types; JITX exported every pin as
  Unspecified, which ERC can't check. Unused pins have no-connect flags, and
  `PWR_FLAG`s (in the project library) mark GND and VREF as powered: ERC can't see
  a source for them, since VREF comes through S1. ERC reports no problems. The
  Pico's VBUS is a power output, because the board takes 5 V from the Pico's USB.
  The Pico's GND5 and GND8 pins are marked no-connect: they aren't routed on the
  board, and the module connects them to its other ground pins.

## Generating the board

`generator/generate_board.py` builds the board through the KiCad 11 API, and needs a
KiCad 11 nightly build: 11.0.0-rc1 generates some footprint text at the wrong angle. It
builds the board from the schematic, the footprint libraries and
`generator/board_layout.json`, which holds the board setup, placement, tracks, vias,
zones and drawings. The meanders on the data lines
are KiCad tuning patterns that KiCad draws to each net's target length; after changing
one, run `generator/tune_patterns.py`. `generator/extract_layout.py`
writes that file from a board. The committed `LogicAnalyzerV2.kicad_pcb` is the
generator's output, and `generator/generate_board.py --check` confirms it still is.
Item UUIDs are derived from the items. After editing the board in KiCad, run
`generator/extract_layout.py --derive-uuids`, which gives new items their derived UUIDs,
updates the layout file and keeps the DRC exclusions pointing at the right items. See
[generator/README.md](generator/README.md) for setup, how to change the board, how the
generated board differs from the hand-made one, and what the API can't do yet.

## Checking a KiCad upgrade

`scripts/compare_kicad_versions.py` runs every check and export with two
versions of `kicad-cli`, and compares the results:

- Gerbers and drill files by shape, not by text.
- The netlist with all fields, the BOM and the placement file.
- ERC and DRC results.
- The channel-skew report.

Each project is this folder, another folder, or `git:<revision>`. To compare the
last KiCad 8 version of the project (commit 1b52ed2, "read pad nets in the
KiCad 9+ board format") with its move to KiCad 11 (commit 1c704fc, before the
board generator and the tuning patterns changed the board):

```
python3 scripts/compare_kicad_versions.py --ref git:1b52ed2 --new git:1c704fc \
    --ref-cli /path/to/kicad8/kicad-cli --new-cli /path/to/kicad11/kicad-cli
```

The move to KiCad 11 was checked with 11.0.0-rc1. Expected differences against
KiCad 8:

- Copper arcs whose ends move by under 0.1 µm.
- The stored plot settings now include Edge.Cuts.
- ERC lists fewer pin-type warnings.
- DRC reports two dangling arcs inside J2 pads.
- The channel-skew spread is 112 ps instead of 109 ps, because KiCad 11 measures
  tracks inside pads differently.

To check a newer KiCad 11 build, compare the current files with the old and the
new `kicad-cli` (leave out `--ref`); everything should match.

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
in the git history, before the commit that removed it. The meanders on the data
lines were drawn in JITX too; they were later replaced with KiCad tuning patterns
of the same lengths.

The project was moved from KiCad 8 to KiCad 11 format with KiCad 11.0.0-rc1.
Fabrication outputs are unchanged: every layer has the same shapes, apart from
copper arcs, whose endpoints KiCad 11 rounds differently (by under 0.1 µm).
