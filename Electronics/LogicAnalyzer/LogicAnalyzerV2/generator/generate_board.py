#!/usr/bin/env python3
"""Build LogicAnalyzerV2.kicad_pcb from the schematic, the footprint libraries and
board_layout.json, through the KiCad 11 API (a headless `kicad-cli api-server`).

Steps:
 1. Copy the project (everything but the board) into the output folder.
 2. Create an empty board in the project, set its layers, page, title block, origins and
    plot settings, and save it.
 3. Write the settings the API can't set (stackup, layer user names, Gerber and SVG plot
    options) into the saved file, and open it again.
 4. Place every footprint from its library at its position, then give it its lock
    state, attributes and field formatting from the layout file, and derived UUIDs
    (derived_uuids.py).
 5. Update the board from the schematic, matching footprints by reference: this links
    them to their symbols and sets field values and pad nets.
 6. Create the other items (drawings, texts, tracks, arcs, vias, zones) with derived
    UUIDs, fill the zones that the layout has no fill for (all zones with
    --refill-zones), and save.

Usage:
    python3 generator/generate_board.py [--layout board_layout.json] [--out DIR]
                                        [--refill-zones] [--replace-board | --check]

--out defaults to generator/out. --replace-board then copies the generated board over
the project's LogicAnalyzerV2.kicad_pcb, keeping that file's line endings; --check
compares the two instead, and exits with status 1 if they differ.

The generated board keeps the format version of the project's board when this KiCad
writes that format for it (see board_api.keep_format_version), so the KiCad 11 the
project's board was saved with can open it.
"""
import argparse
import difflib
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import board_api as api  # noqa: E402
import tuning  # noqa: E402
from derived_uuids import child_uuids, field_uuid, footprint_uuid, item_uuids  # noqa: E402
from layout_json import from_json, layer_enum_name, merge, to_json  # noqa: E402
from kipy.annotation import ForwardAnnotationSettings  # noqa: E402
from kipy.geometry import Angle, Vector2  # noqa: E402
from kipy.proto.board import board_commands_pb2 as BC  # noqa: E402
from kipy.proto.board import board_types_pb2 as BT  # noqa: E402
from kipy.proto.common.commands import annotation_commands_pb2 as AC  # noqa: E402
from kipy.proto.common.commands import editor_commands_pb2 as EC  # noqa: E402
from kipy.proto.common.types import DocumentType  # noqa: E402
from kipy.proto.common.types import KiCadObjectType as KOT  # noqa: E402
from kipy.proto.common.types import base_types_pb2 as BaseT  # noqa: E402
from kipy.util import pack_any  # noqa: E402
from google.protobuf.empty_pb2 import Empty  # noqa: E402

STANDARD_FIELDS = {'Reference': 'reference_field', 'Value': 'value_field',
                   'Datasheet': 'datasheet_field', 'Description': 'description_field'}
# Not copied into the generated project
SKIP = {'generator', 'output', 'scripts', '.history', '.git', '__pycache__'}
SKIP_SUFFIXES = ('.kicad_pcb', '.kicad_prl', '.lck', '-backups')


def copy_project(src, dst):
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        if name in SKIP or name.startswith('_autosave') or name.endswith(SKIP_SUFFIXES):
            continue
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True)
        else:
            shutil.copy2(s, d)


def board_layer(name):
    return BT.BoardLayer.Value(layer_enum_name(name))


def apply_setup(kicad, doc, setup):
    send = lambda msg, resp=Empty: api.send(kicad, msg, resp)  # noqa: E731
    layers = [board_layer(n) for n in setup['layers']]
    send(BC.SetBoardEnabledLayers(board=doc, copper_layer_count=setup['copper_layers'],
                                  layers=layers), BC.BoardEnabledLayersResponse)
    # SetPageSettings answers with the new page settings
    send(EC.SetPageSettings(document=doc,
                            page_settings=from_json(setup['page'], BaseT.PageSettings())),
         BaseT.PageSettings)
    send(EC.SetTitleBlockInfo(document=doc,
                              title_block=from_json(setup['title_block'], BaseT.TitleBlockInfo())))
    for name, kind in (('grid', BC.BOT_GRID), ('drill', BC.BOT_DRILL)):
        origin = from_json(setup['origins'][name], BaseT.Vector2())
        send(BC.SetBoardOrigin(board=doc, type=kind, origin=origin))
    plot = BC.SetBoardPlotSettings(board=doc)
    from_json(setup['plot'], plot.plot_settings)
    send(plot)


def set_message_field(msg, key, value):
    msg.ClearField(key)
    from_json({key: value}, msg)


def set_field(target, data, fp, ref):
    """Replace footprint field `target` (a Field) with `data`, keeping its FieldId.
    Its UUID is the layout's, or else derived from the footprint reference and name."""
    field_id = BT.FieldId()
    field_id.CopyFrom(target.id)
    target.Clear()
    from_json(data, target)
    target.id.CopyFrom(field_id)
    if not target.text.id.value:
        target.text.id.value = field_uuid(ref, target.name)
    pos = target.text.text.position
    pos.x_nm += fp.position.x_nm
    pos.y_nm += fp.position.y_nm


def build_footprint(placed, entry):
    """The placed library footprint `placed` (FootprintInstance) made into `entry`."""
    ref = entry['ref']
    fp = BT.FootprintInstance()
    fp.CopyFrom(placed)
    fp.id.value = entry.get('id') or footprint_uuid(ref)
    for key, value in entry.items():
        if key in ('ref', 'lib', 'fields', 'id'):
            continue
        set_message_field(fp, key, value)

    fields = {f['name']: f for f in entry.get('fields', [])}
    for name, attr in STANDARD_FIELDS.items():
        if name in fields:
            set_field(getattr(fp, attr), fields[name], fp, ref)
    items = list(fp.definition.items)
    del fp.definition.items[:]
    seen = set()
    for item in items:
        if item.Is(BT.Field.DESCRIPTOR):
            field = BT.Field()
            item.Unpack(field)
            if field.name not in fields:
                continue  # in the library but not on the board
            set_field(field, fields[field.name], fp, ref)
            seen.add(field.name)
            item = pack_any(field)
        fp.definition.items.append(item)
    for name, data in fields.items():
        if name in STANDARD_FIELDS or name in seen:
            continue
        field = BT.Field()
        set_field(field, data, fp, ref)
        fp.definition.items.append(pack_any(field))

    indexes = [i for i, item in enumerate(fp.definition.items) if api.has_uuid(item)]
    children = [api.unpack(fp.definition.items[i]) for i in indexes]
    for index, child, uuid in zip(indexes, children, child_uuids(ref, children)):
        child.id.value = uuid
        fp.definition.items[index].Pack(child)
    return fp


def _same_angle(a, b):
    return abs((a - b + 180.0) % 360.0 - 180.0) < 1e-6


def place_from_library(kicad, board, entry):
    """Place `entry`'s library footprint where the layout has it.

    The footprint is rotated before it is flipped to the back, and flipping changes the
    angle (left-right: a -> 180 - a, top-bottom: a -> -a), so for the back try the angle
    that ends up at the layout's orientation. Only the result has the right pads and
    drawings: changing the orientation afterwards doesn't move them.
    """
    position = Vector2(from_json(entry['position'], BaseT.Vector2()))
    layer = board_layer(entry.get('layer', 'F.Cu'))
    want = entry.get('orientation', 0.0)
    tries = [want] if layer == BT.BL_F_Cu else [180.0 - want, -want, want]
    for angle in tries:
        fp = board.place_footprint_from_library(
            entry['lib'], position, Angle.from_degrees(angle), layer).proto
        if _same_angle(fp.orientation.value_degrees, want):
            return fp
        api.remove_items(kicad, board._doc, [fp.id])
    raise RuntimeError(f"{entry['ref']}: can't place {entry['lib']} at {want} degrees")


def place_footprints(kicad, board, section):
    defaults = section.get('defaults', {})
    entries = [merge(defaults, e) for e in section['items']]
    api.check_unique_references([e['ref'] for e in entries])
    placed = [place_from_library(kicad, board, e) for e in entries]
    final = [build_footprint(p, e) for p, e in zip(placed, entries)]
    doc = board._doc
    # Placing gives each footprint a new UUID, which can't be changed afterwards: take
    # them out again and create them with the derived UUIDs. Creating gives the pads,
    # drawings and fields new UUIDs too; updating them puts the derived ones back.
    api.remove_items(kicad, doc, [p.id for p in placed])
    api.create_items(kicad, doc, final, 'footprints')
    api.update_items(kicad, doc, final, 'footprints')
    return len(final)


def update_from_schematic(kicad):
    settings = ForwardAnnotationSettings()
    settings.match_mode = AC.AMM_REFERENCE  # the layout's footprints have no symbol links yet
    settings.update_fields = True
    settings.delete_extra_footprints = False  # keep board-only footprints (holes, logo)
    settings.update_footprints = False
    settings.transfer_groups = False
    result = kicad.update_board_from_schematic(settings)
    if result.error_count:
        raise RuntimeError('Update PCB from schematic failed:\n' + result.report)
    return result


def create_board_items(kicad, doc, layout):
    """Create every non-footprint item. Returns the zones as created."""
    counts, zones = {}, []
    for section, _, cls in api.ITEM_KINDS:
        messages = api.layout_item_messages(layout, section, cls)
        if not messages:
            continue
        api.create_items(kicad, doc, messages, section)
        counts[section] = len(messages)
        if section == 'zones':
            zones = messages
    print('Created ' + ', '.join(f'{v} {k}' for k, v in counts.items()))
    return zones


def create_tuning_patterns(kicad, doc, layout):
    """Draw each tuning pattern's baseline and create the pattern on it, in layout
    order (a pattern avoids the copper of those made before it, so the order matters).
    Returns the patterns and {generated track UUID: derived UUID}."""
    patterns = tuning.pattern_messages(layout)
    for entry, msg in patterns:
        api.create_items(kicad, doc, tuning.baseline_tracks(entry, msg), 'baseline tracks')
        api.create_items(kicad, doc, [msg], f"tuning pattern on {entry['net']}")
    tracks = (api.get_items(kicad, doc, KOT.KOT_PCB_TRACE, BT.Track)
              + api.get_items(kicad, doc, KOT.KOT_PCB_ARC, BT.Arc))
    by_id = {t.id.value: t for t in tracks}
    made = {g.id.value: g for g in api.get_items(kicad, doc, KOT.KOT_PCB_GENERATOR, BT.TuningPattern)}
    uuid_map = {}
    member_ids = set()
    for entry, msg in patterns:
        g = made[msg.id.value]
        members = [by_id[m.value] for m in g.members if m.value in by_id]
        for k, t in enumerate(tuning.order_members(members, g.origin)):
            uuid_map[t.id.value] = tuning.member_uuid(msg.id.value, k)
            member_ids.add(t.id.value)
    # KiCad also redraws the tracks the baseline joins (it merges straight pieces and
    # may turn tracks round), with new random UUIDs: give every other track the UUID
    # derived from its content, as if it came from the layout file. Identical tracks
    # are interchangeable, so the order doesn't matter.
    for section, cls in (('tracks', BT.Track), ('arcs', BT.Arc)):
        others = [t for t in tracks if type(t) is cls and t.id.value not in member_ids]
        contents = []
        for t in others:
            m = cls()
            m.CopyFrom(t)
            for name in ('id', 'parent'):  # what the extractor leaves out
                if name in m.DESCRIPTOR.fields_by_name:
                    m.ClearField(name)
            contents.append(from_json(to_json(m), cls()))
        for t, uuid in zip(others, item_uuids(section, contents)):
            if t.id.value != uuid:
                uuid_map[t.id.value] = uuid
    if patterns:
        print(f'Created {len(patterns)} tuning patterns')
    return patterns, uuid_map


def derive_generated_uuids(board_path, uuid_map, kicad_cli):
    """Give the tracks KiCad generated their derived UUIDs, in the saved board file,
    and have KiCad save it again, which puts the items in the order it gives them."""
    with open(board_path, encoding='utf-8') as f:
        text = tuning.replace_uuids(f.read(), uuid_map)
    with tempfile.TemporaryDirectory(prefix='generate-board-') as tmp:
        text = api.resave(text, kicad_cli, tmp)
    with open(board_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def generate(layout, out_dir, kicad_cli, refill=False):
    """Generate the board into `out_dir`. Returns the board's path and, for each tuning
    pattern, (net, target length, routed length as KiCad's DRC measures it) in mm."""
    copy_project(api.PROJECT_DIR, out_dir)
    board_path = os.path.join(out_dir, api.NAME + '.kicad_pcb')
    if os.path.exists(board_path):
        os.remove(board_path)
    kicad = api.start(kicad_cli, os.path.join(out_dir, api.NAME + '.kicad_sch'))
    try:
        print(f'KiCad {kicad.get_version().full_version}')
        kicad.create_document(board_path, DocumentType.DOCTYPE_PCB)
        board = kicad.get_board()
        apply_setup(kicad, board._doc, layout['setup'])
        board.save()
        kicad.close_document(board._doc)

        with open(board_path, encoding='utf-8') as f:
            text = f.read()
        with open(board_path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(api.write_file_only_settings(text, layout['setup']['file_only']))
        kicad.open_document(board_path, DocumentType.DOCTYPE_PCB)
        board = kicad.get_board()

        api.load_footprint_libraries(
            kicad, {e['lib'].split(':')[0] for e in layout['footprints']['items']})
        n = place_footprints(kicad, board, layout['footprints'])
        print(f'Placed {n} footprints')
        result = update_from_schematic(kicad)
        print(f'Updated from schematic: {result.warning_count} warnings')
        zones = create_board_items(kicad, board._doc, layout)
        patterns, uuid_map = create_tuning_patterns(kicad, board._doc, layout)
        to_fill = [z.id for z in zones if refill or not z.filled_polygons]
        if to_fill:
            board.refill_zones(None if len(to_fill) == len(zones) else to_fill)
            print(f'Filled {len(to_fill)} zones')
        board.save()
    finally:
        api.stop(kicad)
    # The server saves the project file with the board, with the DRC exclusions of the
    # empty board it started from (none) and its own defaults for new settings. The
    # project file is an input here, so put the original back.
    pro = api.NAME + '.kicad_pro'
    shutil.copy2(os.path.join(api.PROJECT_DIR, pro), os.path.join(out_dir, pro))
    for name in os.listdir(out_dir):
        if name.endswith('.lck'):
            os.remove(os.path.join(out_dir, name))
    if uuid_map:
        derive_generated_uuids(board_path, uuid_map, kicad_cli)
    keep_project_board_version(board_path, kicad_cli)
    report = []
    if patterns:
        lengths = tuning.drc_lengths_mm(board_path, {e['net'] for e, _ in patterns}, kicad_cli)
        report = [(e['net'], m.target_length.opt / 1e6, lengths.get(e['net'], 0.0)) for e, m in patterns]
    return board_path, report


def keep_project_board_version(board_path, kicad_cli):
    """Give the generated board the format version of the project's board, if this
    KiCad writes that format for it, so the KiCad 11 that saved the project's board
    can open the generated one too (KiCad refuses files of a newer format version)."""
    project_board = os.path.join(api.PROJECT_DIR, api.NAME + '.kicad_pcb')
    if not os.path.exists(project_board):
        return
    with open(project_board, encoding='utf-8') as f:
        old_text = f.read()
    with open(board_path, encoding='utf-8') as f:
        text = f.read()
    with tempfile.TemporaryDirectory(prefix='generate-board-') as tmp:
        new_text = api.keep_format_version(text, old_text, kicad_cli, tmp)
    if new_text != text:
        with open(board_path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(new_text)
        print(f'Kept the format version of the project board, {api.version_line(new_text)}')


def replace_board(generated, target):
    with open(target, 'rb') as f:
        crlf = b'\r\n' in f.read(4096)
    with open(generated, encoding='utf-8') as f:
        text = f.read()
    with open(target, 'w', encoding='utf-8', newline='\r\n' if crlf else '\n') as f:
        f.write(text)


def check_board(generated, target, max_lines=60):
    """Print how the project's board differs from the generated one. True if it doesn't."""
    with open(generated, encoding='utf-8') as f:
        new = f.read().splitlines()
    with open(target, encoding='utf-8') as f:
        old = f.read().splitlines()
    if new == old:
        print(f'{os.path.relpath(target)} is what the generator makes from the layout')
        return True
    diff = list(difflib.unified_diff(old, new, os.path.relpath(target),
                                     os.path.relpath(generated), lineterm=''))
    changed = sum(1 for line in diff[2:] if line[:1] in '+-')
    print('\n'.join(diff[:max_lines]))
    if len(diff) > max_lines:
        print(f'... ({len(diff) - max_lines} more diff lines)')
    print(f'{os.path.relpath(target)} differs from the generated board in {changed} lines')
    return False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--layout', default=api.DEFAULT_LAYOUT)
    ap.add_argument('--out', default=os.path.join(api.HERE, 'out'),
                    help='folder for the generated project (default: generator/out)')
    ap.add_argument('--kicad-cli', help='kicad-cli from KiCad 11 (default: $KICAD_CLI or PATH)')
    ap.add_argument('--refill-zones', action='store_true',
                    help='fill all zones again instead of using the fills in the layout')
    ap.add_argument('--replace-board', action='store_true',
                    help="copy the generated board over the project's .kicad_pcb")
    ap.add_argument('--check', action='store_true',
                    help="compare the project's .kicad_pcb with the generated board; "
                         'exit status 1 if they differ')
    args = ap.parse_args()
    if args.check and args.replace_board:
        ap.error('--check and --replace-board exclude each other')

    with open(args.layout, encoding='utf-8') as f:
        layout = json.load(f)
    out_dir = os.path.abspath(args.out)
    if os.path.abspath(out_dir) == api.PROJECT_DIR:
        raise SystemExit('--out must not be the project folder; use --replace-board')
    board, report = generate(layout, out_dir, api.find_kicad_cli(args.kicad_cli), args.refill_zones)
    print(f'Wrote {os.path.relpath(board)}')
    off = [(n, t, got) for n, t, got in report if abs(got - t) > tuning.LENGTH_TOLERANCE_MM]
    if off:
        for n, t, got in off:
            print(f'error: {n} is {got:.6f} mm long, its tuning pattern targets {t:.6f} mm')
        raise SystemExit(f'{len(off)} tuned nets are off their target length by more than '
                         f'{tuning.LENGTH_TOLERANCE_MM * 1000:g} um; run tune_patterns.py')
    if report:
        worst = max(abs(got - t) for _, t, got in report)
        print(f'{len(report)} tuned nets within {worst * 1000:.1f} um of their target length')
    target = os.path.join(api.PROJECT_DIR, api.NAME + '.kicad_pcb')
    if args.replace_board:
        replace_board(board, target)
        print(f'Replaced {os.path.relpath(target)}')
    if args.check and not check_board(board, target):
        sys.exit(1)


if __name__ == '__main__':
    main()
