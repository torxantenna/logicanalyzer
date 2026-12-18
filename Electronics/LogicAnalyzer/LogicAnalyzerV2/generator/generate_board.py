#!/usr/bin/env python3
"""Build LogicAnalyzerV2.kicad_pcb from the schematic, the footprint libraries and
board_layout.json, through the KiCad 11 API (a headless `kicad-cli api-server`).

Steps:
 1. Copy the project (everything but the board) into the output folder.
 2. Create an empty board in the project, set its layers, page, title block, origins and
    plot settings, and save it.
 3. Write the settings the API can't set (stackup, layer user names, Gerber and SVG plot
    options) into the saved file, and open it again.
 4. Place every footprint from its library at its position, then give it the UUIDs,
    lock state, attributes and field formatting from the layout file.
 5. Update the board from the schematic, matching footprints by reference: this links
    them to their symbols and sets field values and pad nets.
 6. Create the other items (drawings, texts, tracks, arcs, vias, zones), fill the zones
    that the layout has no fill for (all zones with --refill-zones), and save.

Usage:
    python3 generator/generate_board.py [--layout board_layout.json] [--out DIR]
                                        [--refill-zones] [--replace-board]

--out defaults to generator/out. --replace-board then copies the generated board over
the project's LogicAnalyzerV2.kicad_pcb, keeping that file's line endings.
"""
import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import board_api as api  # noqa: E402
from layout_json import from_json, layer_enum_name, merge  # noqa: E402
from kipy.annotation import ForwardAnnotationSettings  # noqa: E402
from kipy.geometry import Angle, Vector2  # noqa: E402
from kipy.proto.board import board_commands_pb2 as BC  # noqa: E402
from kipy.proto.board import board_types_pb2 as BT  # noqa: E402
from kipy.proto.common.commands import annotation_commands_pb2 as AC  # noqa: E402
from kipy.proto.common.commands import editor_commands_pb2 as EC  # noqa: E402
from kipy.proto.common.types import DocumentType  # noqa: E402
from kipy.proto.common.types import base_types_pb2 as BaseT  # noqa: E402
from kipy.proto.common.types.base_types_pb2 import KIID  # noqa: E402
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


def set_field(target, data, fp_position):
    """Replace footprint field `target` (a Field) with `data`, keeping its FieldId."""
    field_id = BT.FieldId()
    field_id.CopyFrom(target.id)
    target.Clear()
    from_json(data, target)
    target.id.CopyFrom(field_id)
    pos = target.text.text.position
    pos.x_nm += fp_position.x_nm
    pos.y_nm += fp_position.y_nm


def build_footprint(placed, entry, warnings):
    """The placed library footprint `placed` (FootprintInstance) made into `entry`."""
    fp = BT.FootprintInstance()
    fp.CopyFrom(placed)
    fp.id.value = entry['id']
    for key, value in entry.items():
        if key in ('ref', 'lib', 'fields', 'child_ids', 'id'):
            continue
        set_message_field(fp, key, value)

    fields = {f['name']: f for f in entry.get('fields', [])}
    for name, attr in STANDARD_FIELDS.items():
        if name in fields:
            set_field(getattr(fp, attr), fields[name], fp.position)
    items = list(fp.definition.items)
    del fp.definition.items[:]
    seen = set()
    for item in items:
        if item.Is(BT.Field.DESCRIPTOR):
            field = BT.Field()
            item.Unpack(field)
            if field.name not in fields:
                continue  # in the library but not on the board
            set_field(field, fields[field.name], fp.position)
            seen.add(field.name)
            item = pack_any(field)
        fp.definition.items.append(item)
    for name, data in fields.items():
        if name in STANDARD_FIELDS or name in seen:
            continue
        field = BT.Field()
        set_field(field, data, fp.position)
        fp.definition.items.append(pack_any(field))

    child_ids = entry.get('child_ids', [])
    children = [i for i, item in enumerate(fp.definition.items) if api.has_uuid(item)]
    if len(children) != len(child_ids):
        warnings.append(f"{entry['ref']}: {entry['lib']} has {len(children)} pads and "
                        f"drawings, the layout {len(child_ids)}; their UUIDs are not restored")
    else:
        for index, uuid in zip(children, child_ids):
            child = api.unpack(fp.definition.items[index])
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


def place_footprints(kicad, board, section, warnings):
    defaults = section.get('defaults', {})
    entries = [merge(defaults, e) for e in section['items']]
    placed = [place_from_library(kicad, board, e) for e in entries]
    final = [build_footprint(p, e, warnings) for p, e in zip(placed, entries)]
    doc = board._doc
    # Placing gives each footprint a new UUID, which can't be changed afterwards: take
    # them out again and create them with the layout's UUIDs. Creating gives the pads,
    # drawings and fields new UUIDs too; updating them puts the layout's back.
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
    counts = {}
    for section, _, cls in api.ITEM_KINDS:
        if section not in layout:
            continue
        data = layout[section]
        messages = [from_json(merge(data.get('defaults'), item), cls()) for item in data['items']]
        api.create_items(kicad, doc, messages, section)
        counts[section] = len(messages)
    return counts


def generate(layout, out_dir, kicad_cli, refill=False):
    copy_project(api.PROJECT_DIR, out_dir)
    board_path = os.path.join(out_dir, api.NAME + '.kicad_pcb')
    if os.path.exists(board_path):
        os.remove(board_path)
    warnings = []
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
        n = place_footprints(kicad, board, layout['footprints'], warnings)
        print(f'Placed {n} footprints')
        result = update_from_schematic(kicad)
        print(f'Updated from schematic: {result.warning_count} warnings')
        counts = create_board_items(kicad, board._doc, layout)
        print('Created ' + ', '.join(f'{v} {k}' for k, v in counts.items()))
        zones = layout.get('zones', {'items': []})
        unfilled = [z['id'] for z in zones['items']
                    if 'filled_polygons' not in merge(zones.get('defaults'), z)]
        if zones['items'] and (refill or unfilled):
            ids = None if refill else [KIID(value=u) for u in unfilled]
            board.refill_zones(ids)
            print(f'Filled {len(ids) if ids else len(zones["items"])} zones')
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
    for w in warnings:
        print('warning: ' + w)
    return board_path


def replace_board(generated, target):
    with open(target, 'rb') as f:
        crlf = b'\r\n' in f.read(4096)
    with open(generated, encoding='utf-8') as f:
        text = f.read()
    with open(target, 'w', encoding='utf-8', newline='\r\n' if crlf else '\n') as f:
        f.write(text)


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
    args = ap.parse_args()

    with open(args.layout, encoding='utf-8') as f:
        layout = json.load(f)
    out_dir = os.path.abspath(args.out)
    if os.path.abspath(out_dir) == api.PROJECT_DIR:
        raise SystemExit('--out must not be the project folder; use --replace-board')
    board = generate(layout, out_dir, api.find_kicad_cli(args.kicad_cli), args.refill_zones)
    print(f'Wrote {os.path.relpath(board)}')
    if args.replace_board:
        target = os.path.join(api.PROJECT_DIR, api.NAME + '.kicad_pcb')
        replace_board(board, target)
        print(f'Replaced {os.path.relpath(target)}')


if __name__ == '__main__':
    main()
