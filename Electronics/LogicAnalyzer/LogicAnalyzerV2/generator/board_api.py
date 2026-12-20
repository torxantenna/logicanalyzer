"""Shared pieces of extract_layout.py and generate_board.py: talking to a headless
KiCad 11 API server, and the few board settings that only the board file can hold."""
import os
import re
import shutil
import signal
import subprocess

from kipy import KiCad
from kipy.proto.common.types import LibraryType
from kipy.proto.board import board_types_pb2 as BT
from kipy.proto.common.commands import editor_commands_pb2 as EC
from kipy.proto.common.types import KiCadObjectType as KOT
from kipy.util import pack_any, unpack_any as unpack

from derived_uuids import item_uuids
from layout_json import from_json, merge

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
NAME = 'LogicAnalyzerV2'
DEFAULT_LAYOUT = os.path.join(HERE, 'board_layout.json')

# Board items other than footprints, in the order they are created. Groups come last
# because they refer to other items.
ITEM_KINDS = [
    ('shapes', KOT.KOT_PCB_SHAPE, BT.BoardGraphicShape),
    ('texts', KOT.KOT_PCB_TEXT, BT.BoardText),
    ('textboxes', KOT.KOT_PCB_TEXTBOX, BT.BoardTextBox),
    ('tables', KOT.KOT_PCB_TABLE, BT.Table),
    ('barcodes', KOT.KOT_PCB_BARCODE, BT.Barcode),
    ('dimensions', KOT.KOT_PCB_DIMENSION, BT.Dimension),
    ('reference_images', KOT.KOT_PCB_REFERENCE_IMAGE, BT.ReferenceImage),
    ('points', KOT.KOT_PCB_POINT, BT.ReferencePoint),
    ('tracks', KOT.KOT_PCB_TRACE, BT.Track),
    ('arcs', KOT.KOT_PCB_ARC, BT.Arc),
    ('vias', KOT.KOT_PCB_VIA, BT.Via),
    ('zones', KOT.KOT_PCB_ZONE, BT.Zone),
    ('groups', KOT.KOT_PCB_GROUP, BT.Group),
]

# pcbplotparams that SetBoardPlotSettings sets. The others (Gerber and SVG format
# options, output folder, ...) have no API and are written into the board file.
API_PLOT_PARAMS = {
    'layerselection', 'plot_on_all_layers_selection', 'mirror', 'plot_black_and_white',
    'psnegative', 'scaleselection', 'sketchpadsonfab', 'hidednponfab', 'sketchdnponfab',
    'crossoutdnponfab', 'plotframeref', 'subtractmaskfromsilk', 'plotpadnumbers',
    'drillshape', 'useauxorigin', 'plotfptext', 'plotreference', 'plotvalue',
    'plotinvisibletext',
}


def has_uuid(any_item):
    """True for footprint children with their own UUID: pads, drawings and texts, but
    not fields (identified by name) or 3D models (which have none)."""
    if any_item.Is(BT.Field.DESCRIPTOR):
        return False
    field = unpack(any_item).DESCRIPTOR.fields_by_name.get('id')
    return field is not None and field.message_type.full_name == 'kiapi.common.types.KIID'


def layout_item_messages(layout, section, cls):
    """The items of a layout section as API messages, each with its UUID: the layout's
    "id" if it has one, otherwise one derived from the item (see derived_uuids.py)."""
    data = layout.get(section)
    if not data:
        return []
    messages = [from_json(merge(data.get('defaults'), item), cls()) for item in data['items']]
    for msg, uuid in zip(messages, item_uuids(section, messages)):
        if not msg.id.value:
            msg.id.value = uuid
    return messages


def is_copper(layer):
    return re.fullmatch(r'BL_(F|B|In\d+)_Cu', BT.BoardLayer.Name(layer)) is not None


def ref_sort_key(ref):
    """C2 before C10; references without a number (G***) last."""
    m = re.fullmatch(r'([A-Za-z_]+)(\d+)', ref)
    return (0, m.group(1), int(m.group(2))) if m else (1, ref, 0)


def check_unique_references(refs):
    """Footprint UUIDs are derived from references, so references must be unique."""
    dupes = sorted({r for r in refs if refs.count(r) > 1}, key=ref_sort_key)
    if dupes:
        raise SystemExit('footprint references must be unique (UUIDs are derived from '
                         'them); annotate the board first: ' + ', '.join(dupes))


def find_kicad_cli(hint=None):
    for cand in (hint, os.environ.get('KICAD_CLI'), 'kicad-cli', 'kicad-cli-nightly'):
        if cand and (os.path.isfile(cand) or shutil.which(cand)):
            return shutil.which(cand) or cand
    raise SystemExit('kicad-cli (KiCad 11) not found: pass --kicad-cli or set KICAD_CLI')


def start(kicad_cli, preload, timeout_ms=300_000):
    """Start `kicad-cli api-server` with `preload` open and connect to it."""
    kicad = KiCad(headless=True, kicad_cli_path=kicad_cli, file_path=preload,
                  timeout_ms=timeout_ms)
    # kipy's check_version() refuses servers newer than the API it was built from;
    # this project uses only calls that KiCad 11.0 has, so it isn't called.
    return kicad


def _child_pids(pid):
    try:
        with open(f'/proc/{pid}/task/{pid}/children') as f:
            return [int(p) for p in f.read().split()]
    except OSError:
        return []


def stop(kicad):
    """Close the connection and stop the server.

    kicad-cli may be a shell script that starts the real kicad-cli as a child (as in the
    kicad-nightly packages); stopping the script would leave the server running, so its
    child processes are stopped too (on Linux)."""
    server = getattr(kicad, '_server', None)
    process = getattr(server, '_process', None)
    children = _child_pids(process.pid) if process is not None else []
    kicad.close()
    for pid in children:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def load_footprint_libraries(kicad, nicknames):
    """Load the footprint libraries and check that the given ones are there.

    This loads every footprint library in the tables: KiCad 11.0 has no handler for
    ReloadLibrary, which would load single libraries. With KiCad's standard library
    installed, the server then takes about 1.6 GB of memory."""
    kicad.load_all_libraries([LibraryType.LT_FOOTPRINT])
    statuses = kicad.wait_for_libraries([LibraryType.LT_FOOTPRINT])
    loaded = {s.nickname for s in statuses}
    missing = sorted(set(nicknames) - loaded)
    if missing:
        raise SystemExit('footprint libraries not in the library tables: ' + ', '.join(missing))


def send(kicad, message, response_type):
    return kicad._client.send(message, response_type)


def get_items(kicad, doc, kind, cls):
    cmd = EC.GetItems()
    cmd.header.document.CopyFrom(doc)
    cmd.types.append(kind)
    out = []
    for item in send(kicad, cmd, EC.GetItemsResponse).items:
        msg = cls()
        item.Unpack(msg)
        out.append(msg)
    return out


def _check(response, results, what):
    failed = [r.status for r in results if r.status.code != EC.ItemStatusCode.ISC_OK]
    if failed:
        details = '; '.join(f'{EC.ItemStatusCode.Name(s.code)}: {s.error_message}'
                            for s in failed[:5])
        raise RuntimeError(f'{what}: {len(failed)} of {len(results)} failed ({details})')


def create_items(kicad, doc, messages, what):
    if not messages:
        return []
    cmd = EC.CreateItems()
    cmd.header.document.CopyFrom(doc)
    cmd.items.extend(pack_any(m) for m in messages)
    response = send(kicad, cmd, EC.CreateItemsResponse)
    _check(response, response.created_items, f'creating {what}')
    return [r.item for r in response.created_items]


def update_items(kicad, doc, messages, what):
    if not messages:
        return []
    cmd = EC.UpdateItems()
    cmd.header.document.CopyFrom(doc)
    cmd.items.extend(pack_any(m) for m in messages)
    response = send(kicad, cmd, EC.UpdateItemsResponse)
    _check(response, response.updated_items, f'updating {what}')
    return [r.item for r in response.updated_items]


def remove_items(kicad, doc, ids):
    if not ids:
        return
    cmd = EC.DeleteItems()
    cmd.header.document.CopyFrom(doc)
    cmd.item_ids.extend(ids)
    send(kicad, cmd, EC.DeleteItemsResponse)


# ------------------------------------------------------- board-file-only settings

def _block_span(text, start):
    """End index (exclusive) of the s-expression starting at text[start] == '('."""
    depth, i, in_str = 0, start, False
    while i < len(text):
        c = text[i]
        if in_str:
            if c == '\\':
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError('unbalanced s-expression')


def find_block(text, head, within=None):
    """(start, end) of the first `(head ...` block, optionally inside span `within`."""
    lo, hi = within or (0, len(text))
    m = re.compile(r'\(' + re.escape(head) + r'[\s)]').search(text, lo, hi)
    if not m:
        return None
    return m.start(), _block_span(text, m.start())


def _block_lines(text, span):
    """The lines of the block at `span`, without its own indentation, tabs as 2 spaces."""
    line_start = text.rfind('\n', 0, span[0]) + 1
    indent = span[0] - line_start
    lines = text[span[0]:span[1]].replace('\r\n', '\n').split('\n')
    out = [lines[0]] + [l[indent:] if l[:indent].strip('\t') == '' else l for l in lines[1:]]
    return [l.replace('\t', '  ') for l in out]


def read_file_only_settings(board_text):
    """Settings the KiCad 11 API can't set, read from a .kicad_pcb file's text."""
    layers = find_block(board_text, 'layers')
    names = {}
    for m in re.finditer(r'\(\d+ "([^"]+)" \w+(?: "([^"]*)")?\)', board_text[slice(*layers)]):
        if m.group(2) is not None:
            names[m.group(1)] = m.group(2)
    setup = find_block(board_text, 'setup')
    stackup = find_block(board_text, 'stackup', setup)
    plot = find_block(board_text, 'pcbplotparams', setup)
    params = {}
    for m in re.finditer(r'\((\w+) ("[^"]*"|[^()\s]+)\)', board_text[slice(*plot)]):
        if m.group(1) not in API_PLOT_PARAMS:
            params[m.group(1)] = m.group(2)
    return {
        'layer_user_names': names,
        'stackup': _block_lines(board_text, stackup) if stackup else None,
        'pcbplotparams': params,
    }


def write_file_only_settings(board_text, settings):
    """Apply `read_file_only_settings` output to a board file's text."""
    names = settings.get('layer_user_names', {})

    def rename(m):
        name = names.get(m.group(2))
        if name is None:
            return m.group(0)
        return f'({m.group(1)} "{m.group(2)}" {m.group(3)} "{name}")'

    lo, hi = find_block(board_text, 'layers')
    layers = re.sub(r'\((\d+) "([^"]+)" (\w+)(?: "[^"]*")?\)', rename, board_text[lo:hi])
    board_text = board_text[:lo] + layers + board_text[hi:]

    if settings.get('stackup'):
        stackup = '\n'.join(settings['stackup'])
        setup = find_block(board_text, 'setup')
        old = find_block(board_text, 'stackup', setup)
        if old:
            board_text = board_text[:old[0]] + stackup + board_text[old[1]:]
        else:
            at = board_text.index('\n', setup[0]) + 1
            board_text = board_text[:at] + stackup + '\n' + board_text[at:]

    setup = find_block(board_text, 'setup')
    lo, hi = find_block(board_text, 'pcbplotparams', setup)
    plot = board_text[lo:hi]
    for key, value in settings.get('pcbplotparams', {}).items():
        plot, n = re.subn(r'\(' + key + r' ("[^"]*"|[^()\s]+)\)', f'({key} {value})', plot)
        if n == 0:
            plot = plot[:-1].rstrip() + f'\n({key} {value})\n)'
    return board_text[:lo] + plot + board_text[hi:]


def version_line(text):
    return re.search(r'\(version \d+\)', text).group(0)


def resave(board_text, kicad_cli, tmp):
    """`board_text` as KiCad saves it (with `kicad-cli pcb upgrade`), with LF endings."""
    path = os.path.join(tmp, 'resave.kicad_pcb')
    with open(path, 'w', encoding='utf-8', newline='') as f:
        f.write(board_text)
    subprocess.run([kicad_cli, 'pcb', 'upgrade', '--force', path], check=True,
                   stdout=subprocess.DEVNULL)
    with open(path, encoding='utf-8') as f:
        return f.read()


def keep_format_version(new_text, old_text, kicad_cli, tmp):
    """`new_text` (saved by this KiCad) with the format version of `old_text`, if this
    KiCad saves `old_text` unchanged apart from its version line: then it writes the
    same format for what the board holds, and an older KiCad 11 can still open it.
    Otherwise `new_text` is returned as it is. Both texts have LF endings."""
    old_version, kicad_version = version_line(old_text), version_line(new_text)
    if old_version == kicad_version:
        return new_text
    unchanged = resave(old_text, kicad_cli, tmp)
    if unchanged.replace(version_line(unchanged), old_version, 1) == old_text:
        return new_text.replace(kicad_version, old_version, 1)
    print(f'note: the board is in the file format of this KiCad, {kicad_version}, '
          f'not {old_version}')
    return new_text
