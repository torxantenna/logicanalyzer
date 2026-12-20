#!/usr/bin/env python3
"""Write the board layout file (board_layout.json) from a .kicad_pcb, using the KiCad 11 API.

The layout file holds what generate_board.py needs on top of the schematic and the
footprint libraries to rebuild the board:

- setup: page, title block, enabled layers, origins, plot settings, and the few settings
  the API can't set (stackup, layer user names, Gerber/SVG plot options), which the
  generator writes into the board file directly.
- footprints: library, placement, lock state, attributes and field formatting. Pads,
  drawings and 3D models come from the library, field values and nets from the
  schematic.
- every other board item (tracks, arcs, vias, zones, drawings, texts, ...), as the API
  describes it, zone fills included. With --no-zone-fills the fills are left out and
  the generator fills the zones again.

Items of a kind keep only what varies between them; what they all share is in that
kind's "defaults". UUIDs are left out: the generator derives them (derived_uuids.py).
With --derive-uuids the board itself gets those UUIDs too, and the project's DRC
exclusions are pointed at them, so that the board and a generated one agree.

Usage:
    python3 generator/extract_layout.py [board.kicad_pcb] [-o board_layout.json]
                                        [--no-zone-fills] [--derive-uuids]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import board_api as api  # noqa: E402
import tuning  # noqa: E402
from derived_uuids import child_uuids, field_uuid, footprint_uuid  # noqa: E402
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


def footprint_entry(fp, uuid_map):
    """The layout entry for footprint `fp`. Adds the footprint's UUIDs, and those of its
    fields, pads and drawings, to `uuid_map` (board UUID -> derived UUID)."""
    ref = fp.reference_field.text.text.text
    lib = f'{fp.definition.id.library_nickname}:{fp.definition.id.entry_name}'
    uuid_map[fp.id.value] = footprint_uuid(ref)
    fields = []
    for field in footprint_fields(fp):
        uuid_map[field.text.id.value] = field_uuid(ref, field.name)
        f = BT.Field()
        f.CopyFrom(field)
        f.ClearField('id')
        f.text.ClearField('id')
        f.text.ClearField('parent')
        # Field positions relative to the footprint, so moving it moves them too
        pos = f.text.text.position
        pos.x_nm -= fp.position.x_nm
        pos.y_nm -= fp.position.y_nm
        fields.append(to_json(f))
    children = [api.unpack(item) for item in fp.definition.items if api.has_uuid(item)]
    for child, uuid in zip(children, child_uuids(ref, children)):
        uuid_map[child.id.value] = uuid

    inst = BT.FootprintInstance()
    inst.CopyFrom(fp)
    for name in ('id', 'definition', 'parent') + STANDARD_FIELDS + SCHEMATIC_LINKS:
        inst.ClearField(name)
    entry = {'ref': ref, 'lib': lib}
    entry.update(to_json(inst))
    entry['fields'] = fields
    return entry


def drop_closing_points(msg):
    """Drop the last point of closed outlines that repeat their first point, as KiCad
    does when the API creates them, so the layout holds what the generator gets."""
    for field, value in msg.ListFields():
        if field.type != field.TYPE_MESSAGE or field.message_type.GetOptions().map_entry:
            continue
        for sub in (value if field.label == field.LABEL_REPEATED else [value]):
            if sub.DESCRIPTOR.full_name == 'kiapi.common.types.PolyLine':
                nodes = sub.nodes
                if (sub.closed and len(nodes) > 2 and nodes[0].HasField('point')
                        and nodes[-1].HasField('point') and nodes[0].point == nodes[-1].point):
                    del nodes[-1]
            else:
                drop_closing_points(sub)


def item_entry(msg, keep_fills=True):
    m = type(msg)()
    m.CopyFrom(msg)
    for name in ('id', 'parent'):
        if name in m.DESCRIPTOR.fields_by_name:
            m.ClearField(name)
    if isinstance(m, BT.Zone) and not keep_fills:
        m.ClearField('filled_polygons')
    drop_closing_points(m)
    return to_json(m)


def item_order(entry):
    """Sort key for board items: by net, then layer, then content."""
    layer = entry.get('layer') or ','.join(entry.get('layers', []))
    return (entry.get('net', ''), layer, json.dumps(entry, sort_keys=True))


def with_defaults(items):
    defaults = common_part(items) or {}
    for item in items:
        remove_part(item, defaults)
    return {'defaults': defaults, 'items': items}


def get_tuning_patterns(kicad, doc):
    """The board's tuning patterns. Other generated items (KiCad has none yet besides
    tuning patterns) would need their own handling."""
    cmd = EC.GetItems()
    cmd.header.document.CopyFrom(doc)
    cmd.types.append(KOT.KOT_PCB_GENERATOR)
    out = []
    for item in api.send(kicad, cmd, EC.GetItemsResponse).items:
        if not item.Is(BT.TuningPattern.DESCRIPTOR):
            raise SystemExit(f'the board has a generated item of type {item.TypeName()}, '
                             'which this extractor does not handle')
        msg = BT.TuningPattern()
        item.Unpack(msg)
        out.append(msg)
    return out


def pattern_entries(patterns, board_text):
    """Layout entries for tuning patterns, and the order to write them in. Origin and
    end are the baseline's first and last points; the tracks they made, their UUIDs
    and the result of the last tuning are left out."""
    in_file = tuning.read_patterns(board_text)
    entries = []
    for g in patterns:
        m = BT.TuningPattern()
        m.CopyFrom(g)
        for name in ('id', 'parent', 'members', 'state', 'origin', 'end'):
            m.ClearField(name)
        extra = in_file[g.id.value]
        entry = {'net': extra['net'], 'width': extra['width'], 'baseline': extra['baseline']}
        entry.update(to_json(m))
        entries.append(entry)
    order = sorted(range(len(entries)), key=lambda k: item_order(entries[k]))
    return order, entries


# --------------------------------------------------------------- derived UUIDs

UUID_TOKEN = re.compile(r'\(uuid "([0-9a-fA-F-]{36})"\)')


def apply_uuids_to_board(board_text, uuid_map):
    """Board file text with every item UUID replaced by its derived one, in the items
    and in tuning patterns' member lists. Also returns the item UUIDs that have none."""
    unmapped = {u for u in UUID_TOKEN.findall(board_text) if u not in uuid_map}
    return tuning.replace_uuids(board_text, uuid_map), unmapped


def drc_violations(board_text, pro_text, kicad_cli, tmp):
    """DRC violations of a board, excluded ones included, from `kicad-cli pcb drc`."""
    board = os.path.join(tmp, 'drc.kicad_pcb')
    with open(board, 'w', encoding='utf-8', newline='') as f:
        f.write(board_text)
    with open(os.path.join(tmp, 'drc.kicad_pro'), 'w', encoding='utf-8', newline='') as f:
        f.write(pro_text)
    report = os.path.join(tmp, 'drc.json')
    subprocess.run([kicad_cli, 'pcb', 'drc', '--format', 'json', '--severity-all',
                    '--severity-exclusions', '-o', report, board],
                   check=True, stdout=subprocess.DEVNULL)
    with open(report, encoding='utf-8') as f:
        return json.load(f)['violations']


def repoint_exclusions(pro_text, uuid_map, violations):
    """Project file text with the DRC exclusions pointing at the derived UUIDs.

    An exclusion matches a DRC marker by its items, in order, and its position, and
    both can change with the UUIDs (KiCad orders the items by UUID, and the position
    depends on that order). So each exclusion takes its items' order and its position
    from the DRC violation of the regenerated board that has the same items."""
    project = json.loads(pro_text)
    exclusions = project['board']['design_settings'].get('drc_exclusions', [])
    by_items = {}
    for v in violations:
        by_items.setdefault(frozenset(i['uuid'] for i in v['items']), []).append(v)
    problems = []
    for e in exclusions:
        marker = e.get('marker', {})
        olds = [item['value'] for item in marker.get('items', [])]
        if any(u not in uuid_map for u in olds):
            problems.append(f'{marker.get("error_type")}: refers to items not on the board')
            continue
        news = [uuid_map[u] for u in olds]
        found = by_items.get(frozenset(news), [])
        if len(found) != 1:
            problems.append(f'{marker.get("error_type")}: {len(found)} DRC violations have '
                            'its items; pointed at them in the same order')
            marker['items'] = [{'value': u} for u in news]
            continue
        v = found[0]
        marker['items'] = [{'value': i['uuid']} for i in v['items']]
        marker['position'] = {'x_nm': str(round(v['pos']['x'] * 1_000_000)),
                              'y_nm': str(round(v['pos']['y'] * 1_000_000))}
    # KiCad writes the project file like this
    return json.dumps(project, indent=2, ensure_ascii=False) + '\n', len(exclusions), problems


def derive_uuids(board, board_text, uuid_map, kicad_cli):
    """Rewrite `board` and its project's DRC exclusions to the derived UUIDs.

    KiCad saves items in an order that depends on their UUIDs, so the board is saved
    again by KiCad afterwards. It keeps its format version if a save of the unchanged
    board changes nothing but that (so an older KiCad 11 can still open it)."""
    new_text, unmapped = apply_uuids_to_board(board_text, uuid_map)
    if unmapped:
        raise SystemExit(f'{len(unmapped)} UUIDs in the board have no derived UUID, '
                         f'e.g. {sorted(unmapped)[0]}; nothing was changed')
    lf_text = board_text.replace('\r\n', '\n')
    pro = os.path.splitext(board)[0] + '.kicad_pro'
    pro_text = None
    if os.path.exists(pro):
        with open(pro, encoding='utf-8', newline='') as f:
            pro_text = f.read()
    with tempfile.TemporaryDirectory(prefix='derive-uuids-') as tmp:
        new_text = api.resave(new_text, kicad_cli, tmp)
        new_text = api.keep_format_version(new_text, lf_text, kicad_cli, tmp)
        if pro_text is not None:
            violations = drc_violations(new_text, pro_text, kicad_cli, tmp)
            pro_text, n, problems = repoint_exclusions(pro_text, uuid_map, violations)
    if '\r\n' in board_text:
        new_text = new_text.replace('\n', '\r\n')

    if pro_text is not None:
        with open(pro, 'w', encoding='utf-8', newline='') as f:
            f.write(pro_text)
        print(f'Re-pointed {n - len(problems)} of {n} DRC exclusions in {os.path.relpath(pro)}')
        for p in problems:
            print('warning: DRC exclusion ' + p)
    with open(board, 'w', encoding='utf-8', newline='') as f:
        f.write(new_text)
    changed = sum(1 for old, new in uuid_map.items() if old != new)
    print(f'Gave {changed} items in {os.path.relpath(board)} their derived UUIDs')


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
        head = {k: v for k, v in fp.items() if k != 'fields'}
        if not fp.get('fields'):
            entries.append('      ' + _line(head))
            continue
        lines = ['      {' + _line(head)[1:-1] + ',', '       "fields": [',
                 ',\n'.join('         ' + _line(f) for f in fp['fields']), '       ]}']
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
    ap.add_argument('--derive-uuids', action='store_true',
                    help="also give the board's items the UUIDs the generator derives, and "
                         "point the project's DRC exclusions at them; nothing else in the "
                         "board file changes")
    args = ap.parse_args()

    board = os.path.abspath(args.board)
    kicad_cli = api.find_kicad_cli(args.kicad_cli)
    with open(board, encoding='utf-8', newline='') as f:
        board_text = f.read()

    # Open a copy, so the API server's lock and local settings files stay out of the project
    with tempfile.TemporaryDirectory(prefix='extract-layout-') as tmp:
        copy = os.path.join(tmp, os.path.basename(board))
        shutil.copy(board, copy)
        pro = os.path.splitext(board)[0] + '.kicad_pro'
        if os.path.exists(pro):
            shutil.copy(pro, tmp)
        kicad = api.start(kicad_cli, copy)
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
            api.check_unique_references([f.reference_field.text.text.text for f in fps])
            uuid_map = {}
            layout['footprints'] = with_defaults([footprint_entry(f, uuid_map) for f in fps])
            counts = {'footprints': len(fps)}
            patterns = get_tuning_patterns(kicad, doc)
            generated = {m.value for g in patterns for m in g.members}
            board_items = {}
            all_tracks = []
            for section, kind, cls in api.ITEM_KINDS:
                items = api.get_items(kicad, doc, kind, cls)
                if section in ('tracks', 'arcs'):
                    all_tracks += items
                    # The tracks a tuning pattern made: the generator has it make them again
                    items = [i for i in items if i.id.value not in generated]
                if not items:
                    continue
                if section == 'groups':
                    raise SystemExit('the board has groups, which refer to items by UUID; '
                                     'this extractor does not handle them yet')
                # In an order that doesn't depend on the UUIDs, which KiCad's does
                entries = [item_entry(i, not args.no_zone_fills) for i in items]
                order = sorted(range(len(items)), key=lambda k: item_order(entries[k]))
                board_items[section] = [items[k] for k in order]
                layout[section] = with_defaults([entries[k] for k in order])
                counts[section] = len(items)
            if patterns:
                order, entries = pattern_entries(patterns, board_text)
                board_items[tuning.SECTION] = [patterns[k] for k in order]
                layout[tuning.SECTION] = with_defaults([entries[k] for k in order])
                counts[tuning.SECTION] = len(patterns)
        finally:
            api.stop(kicad)

    # The generator's UUIDs for the board's items, worked out from the layout file
    # just as the generator does it
    for section, _, cls in api.ITEM_KINDS:
        if section in board_items:
            derived = api.layout_item_messages(layout, section, cls)
            for old, new in zip(board_items[section], derived):
                uuid_map[old.id.value] = new.id.value
    if tuning.SECTION in board_items:
        by_id = {t.id.value: t for t in all_tracks}
        for old, (_, new) in zip(board_items[tuning.SECTION], tuning.pattern_messages(layout)):
            uuid_map[old.id.value] = new.id.value
            members = [by_id[m.value] for m in old.members if m.value in by_id]
            for k, t in enumerate(tuning.order_members(members, old.origin)):
                uuid_map[t.id.value] = tuning.member_uuid(new.id.value, k)

    with open(args.output, 'w', encoding='utf-8', newline='\n') as f:
        f.write(dumps_layout(layout))
    print(f'Wrote {os.path.relpath(args.output)}: '
          + ', '.join(f'{n} {k}' for k, n in counts.items()))
    if args.derive_uuids:
        derive_uuids(board, board_text, uuid_map, kicad_cli)


if __name__ == '__main__':
    main()
