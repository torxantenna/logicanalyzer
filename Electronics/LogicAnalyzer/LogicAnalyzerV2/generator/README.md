# Generating the board with the KiCad 11 API

`generate_board.py` builds `LogicAnalyzerV2.kicad_pcb` from three inputs, using the
KiCad 11 IPC API through a headless `kicad-cli api-server`:

- the schematic, which provides the footprints' symbols, field values and nets;
- the footprint libraries (`LogicAnalyzerV2.pretty`, `custom/Logo.pretty` and KiCad's
  `MountingHole`), which provide pads, drawings and 3D models;
- `board_layout.json`, which provides everything else: board setup, footprint placement,
  tracks, vias, zones and drawings.

`extract_layout.py` writes `board_layout.json` from a board.

The committed `LogicAnalyzerV2.kicad_pcb` is the generator's output: generating from the
committed layout gives the same file, byte for byte apart from line endings, and
`generate_board.py --check` confirms it. The board can still be edited in KiCad; see
[Changing the board](#changing-the-board).

## Setup

- KiCad 11 (checked with 11.0.0-rc1), with KiCad's standard footprint library, for
  `MountingHole`. On Ubuntu that is `kicad` and `kicad-footprints` from the KiCad PPA
  (`kicad-nightly` and `kicad-nightly-footprints` until 11.0 is released). The global
  footprint library table must list `MountingHole`; a fresh KiCad install creates it.
- Python 3.9 or newer, with kicad-python built for the KiCad 11 API. The released
  kicad-python 0.9.x only has KiCad 10's API; use the nightly build:

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r generator/requirements.txt
```

Commands below run from the project folder. If `kicad-cli` isn't on `PATH` as
`kicad-cli` or `kicad-cli-nightly`, pass `--kicad-cli /path/to/kicad-cli` or set
`KICAD_CLI`.

## Usage

Generate the board into `generator/out/`, a full copy of the project:

```bash
.venv/bin/python generator/generate_board.py
```

Check that the project's board is what the generator makes (exit status 1, and the
first lines of the diff, if not):

```bash
.venv/bin/python generator/generate_board.py --check
```

Generate the board and copy it over `LogicAnalyzerV2.kicad_pcb`, keeping that file's
CRLF line endings:

```bash
.venv/bin/python generator/generate_board.py --replace-board
```

Compare a generated board with the project's board by what KiCad makes from them:
Gerbers and drill files by shape, netlist, BOM, placement, ERC, DRC and channel skew.

```bash
python3 scripts/compare_kicad_versions.py --new generator/out --ref-cli kicad-cli --new-cli kicad-cli
```

Options:

- `generate_board.py --refill-zones` fills the zones again instead of using the fills
  stored in the layout. Use it after changing tracks or zones in the layout file.
- `extract_layout.py --no-zone-fills` leaves the fills out of the layout file (about
  half its size); the generator then fills the zones.

The generated board keeps the file format version of the project's board (20261031,
KiCad 11.0.0-rc1) when the KiCad running the generator writes that same format for it:
the generator checks that saving the project's board changes nothing but the version
line. KiCad refuses to open a file with a newer format version, and nightly builds
write newer ones (20261217 for build 57c10c0b43~192) without changing the format of
anything this board has.

A run takes about 6 seconds. The server loads every footprint library in the library
tables and needs about 1.6 GB of memory with KiCad's standard library installed.

## Changing the board

Either way, the committed board ends up as the generator's output.

In KiCad: edit and save `LogicAnalyzerV2.kicad_pcb`, then write the layout file again
and give the new items the UUIDs the generator derives (see [UUIDs](#uuids)), and check
that the generator reproduces the board:

```bash
.venv/bin/python generator/extract_layout.py --derive-uuids
```

```bash
.venv/bin/python generator/generate_board.py --check
```

If `--check` reports differences, the board has something the layout file doesn't
capture, such as a footprint changed on the board but not in its library (the
generator places footprints from the libraries). Put the change in the library or the
layout file, or accept the generator's version with `--replace-board`.

In the layout file: edit `board_layout.json`, then run `generate_board.py
--replace-board`, with `--refill-zones` if tracks or zones changed.

Footprint references must be unique: both scripts stop if two footprints share one,
because footprint UUIDs are derived from references. Groups aren't supported yet;
`extract_layout.py` stops if the board has any.

## The layout file

`board_layout.json` has one section per kind of item. Lengths are in mm with up to 6
decimals (KiCad's 1 nm resolution), angles are in degrees, and layers have their KiCad
names (`F.Cu`, `User.1`). Values that all items of a kind share are in the section's
`defaults`, and items list only what varies. Tracks, arcs and vias take one line each:

```json
{"start": [121.084714, 93.523911], "end": [121.222799, 93.499949], "width": 0.13, "layer": "F.Cu", "net": "/DIN1"}
```

Items are the KiCad API's protobuf messages (`kiapi.board.types.Track` and so on),
written by `layout_json.py`. Any field the API has can be added.

- `setup`: page, title block, enabled layers, origins and plot settings, all set
  through the API, and `file_only`: the stackup, layer user names (User.1 is
  "Board Edge") and Gerber and SVG plot options. The API can't set these, so the
  generator writes them into the board file and opens it again.
- `footprints`: library, position, orientation, side, lock state, attributes, and the
  formatting of every field, sorted by reference. Field positions are relative to the
  footprint.
- `shapes`, `texts`, `tracks`, `arcs`, `vias`, `zones`: as KiCad has them, with zone
  fills, sorted by net, then layer. Closed outlines don't repeat their first point at
  the end; KiCad drops that point when the API creates them.

The file has no UUIDs: the generator derives them.

## UUIDs

The generator gives every item a UUID derived from what it is (`derived_uuids.py`), so
generating twice gives the same file, and only what changed in the layout changes in
the board:

- a footprint's from its reference (`footprint/U3`);
- a pad's from the reference, pad number, and which pad with that number it is;
- the footprint's other drawings and texts from the reference, item type and index;
- a field's from the reference and field name;
- every other item from its content in the layout file (zone fills left out). Editing
  a track gives it a new UUID; adding or removing one changes no other.

An `"id"` written into an item in the layout file is used instead.

UUIDs matter for two things here. DRC exclusions in `LogicAnalyzerV2.kicad_pro` refer to
items by UUID: there are two, silkscreen overlaps between J1's and D1's reference and
their footprint outlines. And KiCad saves items in an order that depends on their UUIDs,
so random UUIDs would reorder most of the board file on every run.

KiCad gives items it creates random (version 4) UUIDs. The derived ones are version 5
UUIDs (RFC 4122, SHA-1 of a name in a fixed namespace), in the same format, and KiCad
reads, keeps and writes them like any other: KiCad 11.0.0-rc1 runs DRC on the board
with both exclusions applied, and saves it unchanged.

After editing the board in KiCad, `extract_layout.py --derive-uuids` gives the items
KiCad added their derived UUIDs:

1. It replaces every UUID in the board file with the derived one and has KiCad save the
   board again, to put the items in KiCad's order. If saving the unchanged board would
   change nothing but the file format version, the board keeps its version, so that the
   KiCad 11 it was saved with can still open it.
2. It points the DRC exclusions at the new UUIDs. An exclusion matches a DRC marker by
   its items, in order, and its position, and both depend on the UUIDs (KiCad lists the
   items in UUID order, and the position depends on that order). So it runs DRC on the
   rewritten board and takes each exclusion's item order and position from the
   violation with the same items. D1's marker moved by 0.08 mm this way.

Running it again changes nothing.

## How the generated board differs from the hand-made one

The hand-made board was replaced with the generated one after the switch to derived
UUIDs. Checked with KiCad 11.0.0-rc1 and with build 57c10c0b43~192:
`compare_kicad_versions.py` reports no differences, so every Gerber layer and drill
file has the same shapes, and the netlist, BOM, placement file, ERC, DRC (both
exclusions applied) and channel skew (112 ps) are the same. 11.0.0-rc1 opens the
generated board and saves it unchanged. The board file differs from the hand-made one
in 674 lines, in these places:

- Footprints are linked to their schematic symbols (`path`, `sheetname`,
  `sheetfile`, unit metadata), and pads have `pinfunction` and `pintype`. This is the
  generator's step 5, "Update PCB from Schematic". The original board came from JITX
  without these links, and KiCad matched it to the schematic by reference.
- H1–H3 use the current `MountingHole_2.7mm_M2.5_DIN965_Pad` from KiCad's library,
  which has a newer description and tags, and sets its pad's zone connection to solid.
  The pad has no net, so the copper is the same.
- 8 polygons drawn in footprints and one board polygon no longer repeat their first
  point at the end. The shapes are the same.

Generating twice gives the same file, and extracting the layout from the generated
board gives the same layout.

## What the KiCad 11 API can't do yet

Found while writing the generator, with KiCad 11.0.0-rc1:

- `UpdateBoardStackup` has no handler (its documentation says "not yet implemented"),
  and nothing sets layer user names, so these go into the board file directly.
- `SetBoardPlotSettings` covers the format-independent options only: Gerber options
  (Protel extensions, X2 attributes, job file), SVG precision and the output folder have
  no API.
- `ReloadLibrary`, which would load single libraries, has no handler, so all footprint
  libraries are loaded.
- `CreateItems` keeps the UUID it is given for a board item, but gives a footprint's
  pads, drawings and fields new UUIDs. `UpdateItems` keeps them, so the generator
  creates footprints and then updates them.
- `PlaceFootprintFromLibrary` gives the footprint a new UUID, which can't be changed
  afterwards. The generator places each footprint (to get its pads and drawings where
  they belong), removes it, and creates it again with the derived UUID.
- A footprint created from a library definition isn't moved to its position: the
  definition's coordinates are taken as board coordinates. Changing a footprint's
  orientation through the API doesn't move its pads either. This is why footprints are
  placed from the library first.
- Placing on the back flips after rotating, so a footprint placed at angle a on B.Cu
  ends up at 180 − a. The generator places at the angle that gives the layout's
  orientation (the logo, at 180° on B.Cu).
- Saving the board also saves the project file, with the DRC exclusions of the empty
  board the server started from and defaults for new settings. The generator copies
  the original `LogicAnalyzerV2.kicad_pro` back afterwards.
- kipy's `check_version()` refuses a KiCad that is newer than the API it was built
  from, so the scripts don't call it.
- With the `kicad-nightly` packages, `kicad-cli` is a shell script that starts the real
  `kicad-cli`, and stopping the server stops only the script. `board_api.stop()` also
  stops the script's child processes.

## Files

| File | Contents |
| --- | --- |
| `generate_board.py` | Builds the board from the schematic, the libraries and the layout file |
| `extract_layout.py` | Writes the layout file from a board |
| `board_layout.json` | The board layout the generator builds `LogicAnalyzerV2.kicad_pcb` from |
| `board_api.py` | Shared code: server start and stop, item calls, the board-file-only settings |
| `layout_json.py` | KiCad API (protobuf) messages to and from the layout file's JSON |
| `derived_uuids.py` | The UUIDs the generator gives items |
| `requirements.txt` | kicad-python version |
