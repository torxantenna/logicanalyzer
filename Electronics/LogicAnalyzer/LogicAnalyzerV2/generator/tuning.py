"""Tuning patterns: KiCad's length-tuning meanders, generated from a baseline track.

The layout file's "tuning_patterns" section has one entry per pattern: a TuningPattern
message (the KiCad API's, without origin and end) plus three keys of its own:

- "net" and "width": the net and width of the baseline track;
- "baseline": the baseline, from the pattern's origin, through any bends, to its end.

The generator draws the baseline as tracks and creates the pattern on it; KiCad then
replaces the baseline with the meandered tracks (the pattern's members). Those tracks
are not in the layout file's "tracks" and "arcs": the pattern makes them.

KiCad gives the tracks it generates random UUIDs. Their derived UUIDs come from the
pattern's UUID and the track's position along the path from the pattern's origin, and
the generator writes them into the saved board file.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile

from kipy.proto.board import board_types_pb2 as BT

from derived_uuids import from_name, item_uuids
from layout_json import from_json, merge, nm

SECTION = 'tuning_patterns'
OWN_KEYS = ('net', 'width', 'baseline')
# How far a net's routed length, as KiCad's DRC measures it, may be from its pattern's
# target length; the generator checks this itself. KiCad's own status ("tuned") is not
# enough: with more amplitude than it needs, KiCad drops meanders from its sums but not
# from the board.
LENGTH_TOLERANCE_MM = 0.002


def entries(layout):
    data = layout.get(SECTION)
    if not data:
        return []
    return [merge(data.get('defaults'), item) for item in data['items']]


def pattern_messages(layout):
    """[(entry, TuningPattern)] in layout order, each with origin, end and its derived
    UUID set."""
    out = []
    for entry in entries(layout):
        msg = from_json({k: v for k, v in entry.items() if k not in OWN_KEYS}, BT.TuningPattern())
        base = entry['baseline']
        msg.origin.x_nm, msg.origin.y_nm = nm(base[0][0]), nm(base[0][1])
        msg.end.x_nm, msg.end.y_nm = nm(base[-1][0]), nm(base[-1][1])
        out.append((entry, msg))
    for (entry, msg), uuid in zip(out, item_uuids(SECTION, [m for _, m in out])):
        if not msg.id.value:
            msg.id.value = uuid
    return out


def baseline_tracks(entry, msg):
    """The tracks of a pattern's baseline, with UUIDs derived from the pattern's."""
    tracks = []
    pts = entry['baseline']
    for k, (a, b) in enumerate(zip(pts, pts[1:])):
        t = BT.Track()
        t.id.value = from_name(f'{msg.id.value}/baseline/{k}')
        t.start.x_nm, t.start.y_nm = nm(a[0]), nm(a[1])
        t.end.x_nm, t.end.y_nm = nm(b[0]), nm(b[1])
        t.width.value_nm = nm(entry['width'])
        t.layer = msg.layer
        t.net.name = entry['net']
        tracks.append(t)
    return tracks


def member_uuid(pattern_uuid, index):
    return from_name(f'{pattern_uuid}/member/{index}')


def order_members(tracks, origin):
    """Member tracks (Track/Arc messages) in order along the path from `origin`.
    Ties are broken by geometry, so the order depends only on the copper."""
    def ends(t):
        return (t.start.x_nm, t.start.y_nm), (t.end.x_nm, t.end.y_nm)

    def geo_key(t):
        (a, b) = ends(t)
        return (min(a, b), max(a, b), isinstance(t, BT.Arc))

    left = sorted(tracks, key=geo_key)
    out = []
    cur = (origin.x_nm, origin.y_nm)
    while left:
        here = [t for t in left if cur in ends(t)]
        if not here:
            break
        # a zero-length piece at this point first, then the one that leads on
        here.sort(key=lambda t: (ends(t)[0] != ends(t)[1], geo_key(t)))
        t = here[0]
        left.remove(t)
        out.append(t)
        a, b = ends(t)
        cur = b if a == cur else a
    return out + left


def drc_lengths_mm(board_path, nets, kicad_cli):
    """{net: routed length in mm} for `nets`, as KiCad's DRC measures them (which is what
    a length constraint checks). KiCad counts a track that runs inside a pad of its net
    from where it leaves the pad, so this can be less than the sum of the tracks."""
    name = os.path.splitext(os.path.basename(board_path))[0]
    condition = ' || '.join("A.NetName == '%s'" % n for n in sorted(nets))
    with tempfile.TemporaryDirectory(prefix='tuning-lengths-') as tmp:
        shutil.copy(board_path, os.path.join(tmp, name + '.kicad_pcb'))
        project = os.path.splitext(board_path)[0] + '.kicad_pro'
        if os.path.exists(project):
            shutil.copy(project, os.path.join(tmp, name + '.kicad_pro'))
        # a rule every net breaks, so the report lists each one's length
        with open(os.path.join(tmp, name + '.kicad_dru'), 'w', encoding='utf-8') as f:
            f.write(f'(version 1)\n(rule "length probe"\n\t(condition "{condition}")\n'
                    '\t(constraint length (max 0.001mm)))\n')
        report = os.path.join(tmp, 'drc.json')
        run = subprocess.run([kicad_cli, 'pcb', 'drc', '--format', 'json', '--units', 'mm',
                              '-o', report, os.path.join(tmp, name + '.kicad_pcb')],
                             capture_output=True, text=True)
        if not os.path.exists(report):
            raise RuntimeError(f'kicad-cli DRC failed:\n{run.stdout}\n{run.stderr}')
        with open(report, encoding='utf-8') as f:
            data = json.load(f)
    out = {}
    for v in data.get('violations', []):
        actual = re.search(r'actual ([\d.]+) mm', v.get('description', ''))
        if v.get('type') != 'length_out_of_range' or not actual:
            continue
        for item in v['items']:
            net = re.search(r'\[([^\]]+)\]', item['description'])
            if net and net.group(1) in nets:
                out[net.group(1)] = float(actual.group(1))
                break
    return out


# ------------------------------------------------------------------- board file

UUID_STRING = re.compile(r'"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')


def replace_uuids(board_text, mapping):
    """Board file text with every quoted UUID in `mapping` replaced, wherever it is:
    an item's (uuid ...) and a tuning pattern's (members ...) list."""
    return UUID_STRING.sub(lambda m: f'"{mapping.get(m.group(1), m.group(1))}"', board_text)


def read_patterns(board_text):
    """{pattern UUID: {"net", "width", "baseline"}} for each tuning pattern in the board
    file: what the API doesn't give (the bends of the baseline between origin and end)
    or gives only through the generated tracks (net and width)."""
    out = {}
    board_text = board_text.replace('\r\n', '\n')
    for m in re.finditer(r'\n\t\(generated\n(.*?)\n\t\)', board_text, re.S):
        block = m.group(1)
        if '(type tuning_pattern)' not in block:
            continue
        uuid = re.search(r'\(uuid "([^"]+)"\)', block).group(1)
        base = re.search(r'\(base_line\s*\(pts((?:\s*\(xy [-\d.]+ [-\d.]+\))*)\s*\)\s*\)', block)
        pts = re.findall(r'\(xy ([-\d.]+) ([-\d.]+)\)', base.group(1)) if base else []
        out[uuid] = {
            'net': re.search(r'\(last_netname "([^"]*)"\)', block).group(1),
            'width': float(re.search(r'\(last_track_width ([\d.]+)\)', block).group(1)),
            'baseline': [[float(x), float(y)] for x, y in pts],
        }
    return out
