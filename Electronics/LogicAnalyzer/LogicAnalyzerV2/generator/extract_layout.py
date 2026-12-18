#!/usr/bin/env python3
"""Write the board layout file (board_layout.json) from a .kicad_pcb, using the KiCad 11 API.

The layout file holds what generate_board.py needs on top of the schematic and the
footprint libraries to rebuild the board:

- setup: page, title block, enabled layers, origins, plot settings, and the few settings
  the API can't set (stackup, layer user names, Gerber/SVG plot options), which the
  generator writes into the board file directly.
- footprints: library, placement, lock state, attributes, field formatting, and the
  UUIDs of the footprint's pads and drawings. Pads, drawings and 3D models come from
  the library, field values and nets from the schematic.
- every other board item (tracks, arcs, vias, zones, drawings, texts, ...), as the API
  describes it, zone fills included. With --no-zone-fills the fills are left out and
  the generator fills the zones again.

Items of a kind keep only what varies between them; what they all share is in that
kind's "defaults".

Usage:
    python3 generator/extract_layout.py [board.kicad_pcb] [-o board_layout.json]
"""
import argparse
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import board_api as api  # noqa: E402
from layout_json import common_part, layer_name, remove_part, to_json  # noqa: E402
from kipy.proto.board import board_commands_pb2 as BC  # noqa: E402
from kipy.proto.board import board_types_pb2 as BT  # noqa: E402
from kipy.proto.common.commands import editor_commands_pb2 as EC  # noqa: E402
from kipy.proto.common.types import KiCadObjectType as KOT  # noqa: E402
from kipy.proto.common.types import base_types_pb2 as BaseT  # noqa: E402

STANDARD_FIELDS = ('reference_field', 'value_field', 'datasheet_field', 'description_field')
# Filled in from the schematic by "Update PCB from Schematic"
SCHEMATIC_LINKS = ('symbol_path', 'symbol_sheet_name', 'symbol_sheet_filename',
                   'symbol_footprint_filters', 'symbol_units')


def footprint_fields(fp):
    fields = [getattr(fp, name) for name in STANDARD_FIELDS]
    for item in fp.definition.items:
        if item.Is(BT.Field.DESCRIPTOR):
            field = BT.Field()
            item.Unpack(field)
            fields.append(field)
    return fields


def footprint_entry(fp):
    ref = fp.reference_field.text.text.text
    lib = f'{fp.definition.id.library_nickname}:{fp.definition.id.entry_name}'
    fields = []
    for field in footprint_fields(fp):
        f = BT.Field()
        f.CopyFrom(field)
        f.ClearField('id')
        f.text.ClearField('parent')
        # Field positions relative to the footprint, so moving it moves them too
        pos = f.text.text.position
        pos.x_nm -= fp.position.x_nm
        pos.y_nm -= fp.position.y_nm
        fields.append(to_json(f))
    child_ids = [api.unpack(item).id.value for item in fp.definition.items
                 if api.has_uuid(item)]

    inst = BT.FootprintInstance()
    inst.CopyFrom(fp)
    for name in ('definition', 'parent') + STANDARD_FIELDS + SCHEMATIC_LINKS:
        inst.ClearField(name)
    entry = {'ref': ref, 'lib': lib}
    entry.update(to_json(inst))
    entry['fields'] = fields
    entry['child_ids'] = child_ids
    return entry


def item_entry(msg, keep_fills=True):
    m = type(msg)()
    m.CopyFrom(msg)
    if m.DESCRIPTOR.fields_by_name.get('parent'):
        m.ClearField('parent')
    if isinstance(m, BT.Zone) and not keep_fills:
        m.ClearField('filled_polygons')
    return to_json(m)


def with_defaults(items):
    defaults = common_part(items) or {}
    defaults.pop('id', None)
    for item in items:
        remove_part(item, defaults)
    return {'defaults': defaults, 'items': items}


def read_setup(kicad, doc, board_text):
    send = lambda msg, resp: api.send(kicad, msg, resp)  # noqa: E731
    layers = send(BC.GetBoardEnabledLayers(board=doc), BC.BoardEnabledLayersResponse)
    page = send(EC.GetPageSettings(document=doc), BaseT.PageSettings)
    title = send(EC.GetTitleBlockInfo(document=doc), BaseT.TitleBlockInfo)
    plot = send(BC.GetBoardPlotSettings(board=doc), BC.BoardPlotSettingsResponse)
    origins = {}
    for name, kind in (('grid', BC.BOT_GRID), ('drill', BC.BOT_DRILL)):
        origins[name] = to_json(send(BC.GetBoardOrigin(board=doc, type=kind), BaseT.Vector2))
    non_copper = [layer_name(BT.BoardLayer.Name(layer)) for layer in layers.layers
                  if not api.is_copper(layer)]
    return {
        'page': to_json(page),
        'title_block': to_json(title),
        'copper_layers': layers.copper_layer_count,
        'layers': non_copper,
        'origins': origins,
        'plot': to_json(plot.plot_settings),
        'file_only': api.read_file_only_settings(board_text),
    }


# --------------------------------------------------------------------- JSON output

def _line(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(', ', ': '))


LONG_LINE = 400  # items longer than this (zones, big polygons) get several lines
POINTS_PER_LINE = 6


def _item(value, indent):
    line = _line(value)
    return line if len(line) <= LONG_LINE else _pretty(value, indent)


def _items_block(section, indent):
    pad = ' ' * indent
    out = [pad + '"defaults": ' + _item(section['defaults'], indent) + ',', pad + '"items": [']
    lines = [pad + '  ' + _item(item, indent + 2) for item in section['items']]
    out.append(',\n'.join(lines))
    out.append(pad + ']')
    return '\n'.join(l for l in out if l)


def _is_point(v):
    return isinstance(v, list) and len(v) == 2 and all(isinstance(c, (int, float)) for c in v)


def _footprints_block(section):
    out = ['    "defaults": ' + _line(section['defaults']) + ',', '    "items": [']
    entries = []
    for fp in section['items']:
        head = {k: v for k, v in fp.items() if k not in ('fields', 'child_ids')}
        lines = ['      {' + _line(head)[1:-1] + ',']
        if 'fields' in fp:
            lines.append('       "fields": [')
            lines.append(',\n'.join('         ' + _line(f) for f in fp['fields']))
            lines.append('       ],')
        lines.append('       "child_ids": ' + _line(fp.get('child_ids', [])) + '}')
        entries.append('\n'.join(lines))
    out.append(',\n'.join(entries))
    out.append('    ]')
    return '\n'.join(out)


def _pretty(value, indent):
    """Indented JSON, with lists of numbers and short lists of strings on one line, and
    lists of points a few points per line."""
    pad = ' ' * indent
    if isinstance(value, dict) and value:
        inner = [f'{pad}  {json.dumps(k)}: {_pretty(v, indent + 2)}' for k, v in value.items()]
        return '{\n' + ',\n'.join(inner) + '\n' + pad + '}'
    if isinstance(value, list) and value and not all(isinstance(v, (int, float)) for v in value):
        one_line = _line(value)
        if len(one_line) <= 100 and not any(isinstance(v, dict) for v in value):
            return one_line
        if all(_is_point(v) for v in value):
            rows = [', '.join(_line(p) for p in value[i:i + POINTS_PER_LINE])
                    for i in range(0, len(value), POINTS_PER_LINE)]
            return '[\n' + ',\n'.join(f'{pad}  {r}' for r in rows) + '\n' + pad + ']'
        inner = [f'{pad}  {_pretty(v, indent + 2)}' for v in value]
        return '[\n' + ',\n'.join(inner) + '\n' + pad + ']'
    return _line(value)


def dumps_layout(layout):
    parts = []
    for key, value in layout.items():
        if key == 'footprints':
            body = '{\n' + _footprints_block(value) + '\n  }'
        elif isinstance(value, dict) and 'items' in value:
            body = '{\n' + _items_block(value, 4) + '\n  }'
        else:
            body = _pretty(value, 2)
        parts.append(f'  {json.dumps(key)}: {body}')
    return '{\n' + ',\n'.join(parts) + '\n}\n'


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('board', nargs='?', default=os.path.join(api.PROJECT_DIR, api.NAME + '.kicad_pcb'))
    ap.add_argument('-o', '--output', default=api.DEFAULT_LAYOUT)
    ap.add_argument('--kicad-cli', help='kicad-cli from KiCad 11 (default: $KICAD_CLI or PATH)')
    ap.add_argument('--no-zone-fills', action='store_true',
                    help='leave zone fills out; the generator then fills the zones again')
    args = ap.parse_args()

    board = os.path.abspath(args.board)
    with open(board, encoding='utf-8', newline='') as f:
        board_text = f.read()

    # Open a copy, so the API server's lock and local settings files stay out of the project
    with tempfile.TemporaryDirectory(prefix='extract-layout-') as tmp:
        copy = os.path.join(tmp, os.path.basename(board))
        shutil.copy(board, copy)
        pro = os.path.splitext(board)[0] + '.kicad_pro'
        if os.path.exists(pro):
            shutil.copy(pro, tmp)
        kicad = api.start(api.find_kicad_cli(args.kicad_cli), copy)
        try:
            doc = kicad.get_board()._doc
            layout = {
                'about': 'LogicAnalyzerV2 board layout for generator/generate_board.py. '
                         'Lengths in mm, angles in degrees. Written by extract_layout.py.',
                'kicad_version': kicad.get_version().full_version,
                'setup': read_setup(kicad, doc, board_text),
            }
            fps = api.get_items(kicad, doc, KOT.KOT_PCB_FOOTPRINT, BT.FootprintInstance)
            fps.sort(key=lambda f: api.ref_sort_key(f.reference_field.text.text.text))
            layout['footprints'] = with_defaults([footprint_entry(f) for f in fps])
            counts = {'footprints': len(fps)}
            for section, kind, cls in api.ITEM_KINDS:
                items = api.get_items(kicad, doc, kind, cls)
                if items:
                    layout[section] = with_defaults(
                        [item_entry(i, not args.no_zone_fills) for i in items])
                    counts[section] = len(items)
        finally:
            api.stop(kicad)

    with open(args.output, 'w', encoding='utf-8', newline='\n') as f:
        f.write(dumps_layout(layout))
    print(f'Wrote {os.path.relpath(args.output)}: '
          + ', '.join(f'{n} {k}' for k, n in counts.items()))


if __name__ == '__main__':
    main()
