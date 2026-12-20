#!/usr/bin/env python3
"""Replace meanders drawn as tracks in board_layout.json with KiCad tuning patterns.

Written for the meanders JITX drew on the data lines (DIN1-12 and DOUT1-14 on F.Cu), run
once to move the layout file to tuning patterns. For each net:

1. Find the meander: from the first to the last arc with the radius most of the net's
   arcs have (the routing corners have another). Meanders made of straight legs and
   rounded corners ("rect") give their baseline direction by the short segments at
   their tips; ones made of arcs only ("wave") are taken along the line from their
   first to their last point.
2. Replace it with its baseline: the track that leads in, extended or shortened to the
   meander's centre line, the centre line (with a bend where its direction changes),
   and the track that leads out.
3. Make a tuning pattern on the baseline with the meander's spacing, corner radius and
   amplitude, starting on the same side, and the net's length (as KiCad measures it on
   the board) as target.

Then it generates the board and lines KiCad's meanders up with the drawn ones: where
KiCad's legs are offset along the baseline, the pattern starts that much further on, or
on the other side if that needs less; this runs twice. Last, tune_patterns.py sets the
amplitudes so every net comes out at its target length.

KiCad draws only rounded-rectangle meanders, so "wave" meanders become those, at the
wave's amplitude and spacing. A wave too long for KiCad to fit one meander gets a
spacing of its baseline divided by 3.5.

Usage:
    python3 generator/convert_meanders.py [--layout board_layout.json] [--board LogicAnalyzerV2.kicad_pcb]
                                          [--nets REGEX] [-o board_layout.json]
"""
import argparse
import collections
import copy
import json
import math
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import board_api as api  # noqa: E402
import tuning  # noqa: E402
from extract_layout import item_order, with_defaults  # noqa: E402
from generate_board import generate  # noqa: E402
from layout_json import merge  # noqa: E402
from tune_patterns import tune  # noqa: E402

ROUTE_RADIUS = 0.265  # the radius JITX rounded routing corners with
TOLERANCE_MM = 0.001  # target length range given to KiCad


# ----------------------------------------------------------------------- geometry

def arc_geom(e):
    """(centre, radius, signed sweep in radians from start to end) of an arc."""
    (x1, y1), (x2, y2), (x3, y3) = e['start'], e['mid'], e['end']
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.dist((ux, uy), (x1, y1))
    cross = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2)
    a1, a3 = math.atan2(y1 - uy, x1 - ux), math.atan2(y3 - uy, x3 - ux)
    sweep = (a3 - a1) % (2 * math.pi) if cross > 0 else -((a1 - a3) % (2 * math.pi))
    return (ux, uy), r, sweep


def elem_len(e):
    if 'mid' in e:
        _, r, sw = arc_geom(e)
        return abs(sw) * r
    return math.dist(e['start'], e['end'])


def sample(e, step=0.01):
    """Points along an element, from its start to its end."""
    if 'mid' in e:
        (cx, cy), r, sw = arc_geom(e)
        t1 = math.atan2(e['start'][1] - cy, e['start'][0] - cx)
        n = max(2, int(abs(sw) * r / step))
        return [(cx + r * math.cos(t1 + sw * i / n), cy + r * math.sin(t1 + sw * i / n)) for i in range(n + 1)]
    n = max(1, int(math.dist(e['start'], e['end']) / step))
    return [(e['start'][0] + (e['end'][0] - e['start'][0]) * i / n,
             e['start'][1] + (e['end'][1] - e['start'][1]) * i / n) for i in range(n + 1)]


def oriented(e, rev):
    """A copy of element `e`, reversed if `rev` (an arc keeps its mid point), that
    remembers the item it came from."""
    return {**e, 'start': e['end'], 'end': e['start'], '_src': e} if rev else {**e, '_src': e}


def chain(elems):
    """Elements of one net and layer as paths: lists of elements oriented along the path."""
    key = lambda p: (round(p[0], 4), round(p[1], 4))  # noqa: E731
    adj = collections.defaultdict(list)
    for i, e in enumerate(elems):
        adj[key(e['start'])].append(i)
        adj[key(e['end'])].append(i)
    used, paths = set(), []
    for s in [k for k, v in adj.items() if len(v) == 1] + list(adj):
        for i in adj[s]:
            if i in used:
                continue
            path, p, j = [], s, i
            while j is not None and j not in used:
                used.add(j)
                e = elems[j]
                rev = key(e['start']) != p
                path.append(oriented(e, rev))
                p = key(path[-1]['end'])
                nxt = [k for k in adj[p] if k not in used]
                j = nxt[0] if len(nxt) == 1 and len(adj[p]) == 2 else None
            paths.append(path)
    return paths


def unit(a):
    return (math.cos(a), math.sin(a))


def direction(e):
    return math.atan2(e['end'][1] - e['start'][1], e['end'][0] - e['start'][0])


def angdiff(a, b):
    return (a - b + math.pi) % (2 * math.pi) - math.pi


def lateral(p, o, d):
    """Signed distance of p from the line through o along unit vector d."""
    return d[0] * (p[1] - o[1]) - d[1] * (p[0] - o[0])


def intersect(p, d, q, e):
    """Intersection of lines p + t d and q + s e, and t; None if parallel."""
    den = d[0] * e[1] - d[1] * e[0]
    if abs(den) < 1e-9:
        return None
    t = ((q[0] - p[0]) * e[1] - (q[1] - p[1]) * e[0]) / den
    return (p[0] + t * d[0], p[1] + t * d[1]), t


def foot(p, line):
    o, d = line['o'], line['d']
    t = (p[0] - o[0]) * d[0] + (p[1] - o[1]) * d[1]
    return (o[0] + t * d[0], o[1] + t * d[1])


def along(pts, dist):
    """The point `dist` along polyline `pts`, and the index of its segment."""
    for k, (a, b) in enumerate(zip(pts, pts[1:])):
        L = math.dist(a, b)
        if dist <= L or k == len(pts) - 2:
            f = dist / L if L else 0
            return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f), k
        dist -= L


def polyline_len(pts):
    return sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))


# ----------------------------------------------------------------------- analysis

def analyze(net, path):
    """The meander on `path`, or None: element range, baseline and parameters."""
    arcs = [e for e in path if 'mid' in e]
    radii = collections.Counter(round(arc_geom(e)[1], 3) for e in arcs
                                if abs(arc_geom(e)[1] - ROUTE_RADIUS) > 0.0015)
    if not radii:
        return None
    rm = radii.most_common(1)[0][0]
    is_m = ['mid' in e and abs(arc_geom(e)[1] - rm) < 0.0025 for e in path]
    i0 = is_m.index(True)
    i1 = len(path) - 1 - is_m[::-1].index(True)
    sweep = lambda e: arc_geom(e)[2]  # noqa: E731
    # tips: straight pieces between two meander corners turning the same way
    tips = [k for k in range(i0 + 1, i1)
            if 'mid' not in path[k] and is_m[k - 1] and is_m[k + 1]
            and abs(abs(math.degrees(sweep(path[k - 1]))) - 90) < 6
            and abs(abs(math.degrees(sweep(path[k + 1]))) - 90) < 6
            and (sweep(path[k - 1]) > 0) == (sweep(path[k + 1]) > 0)]
    entry, exit_ = path[i0]['start'], path[i1]['end']
    if len(tips) >= 2:
        kind = 'rect'
        groups = [[tips[0]]]
        for k in tips[1:]:
            if abs(math.degrees(angdiff(direction(path[k]), direction(path[groups[-1][-1]])))) > 1.5:
                groups.append([k])
            else:
                groups[-1].append(k)
        merged = []
        for g in groups:  # a direction needs two tips to place a centre line
            if merged and (len(g) < 2 or len(merged[-1]) < 2):
                merged[-1] += g
            else:
                merged.append(g)
        lines = []
        for g in merged:
            d = unit(math.atan2(sum(math.sin(direction(path[k])) for k in g),
                                sum(math.cos(direction(path[k])) for k in g)))
            mids = [((path[k]['start'][0] + path[k]['end'][0]) / 2,
                     (path[k]['start'][1] + path[k]['end'][1]) / 2) for k in g]
            pairs = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in zip(mids, mids[1:])]
            o = (sum(p[0] for p in pairs) / len(pairs), sum(p[1] for p in pairs) / len(pairs))
            amps = sorted(abs(lateral(m, o, d)) for m in mids)
            lines.append({'o': o, 'd': d, 'amp': amps[len(amps) // 2],
                          'spacing': sorted(elem_len(path[k]) for k in g)[len(g) // 2] + 2 * rm,
                          'side': 1 if lateral(mids[0], o, d) > 0 else -1})
    else:
        kind = 'wave'
        n = math.dist(entry, exit_)
        d = ((exit_[0] - entry[0]) / n, (exit_[1] - entry[1]) / n)
        lat = [lateral(p, entry, d) for e in path[i0:i1 + 1] for p in sample(e)]
        peak = max(abs(v) for v in lat)
        signs = [1 if v > 0.3 * peak else -1 for v in lat if abs(v) > 0.3 * peak]
        lobes = 1 + sum(1 for a, b in zip(signs, signs[1:]) if a != b)
        lines = [{'o': entry, 'd': d, 'amp': peak, 'spacing': min(n / lobes, n / 3.5), 'side': signs[0]}]

    # baseline: lead-in, centre line(s), lead-out
    lead_in = path[i0 - 1] if i0 > 0 and 'mid' not in path[i0 - 1] else None
    lead_out = path[i1 + 1] if i1 + 1 < len(path) and 'mid' not in path[i1 + 1] else None
    first, last = lines[0], lines[-1]
    # Where the lead-in runs into the centre line ahead of the meander, it is extended
    # or cut to meet it; otherwise a short jog joins the meander's entry to the line.
    pts, trim_in, trim_out, jog_in, jog_out = [], False, False, None, None
    if kind == 'wave':
        pts.append(entry)
    else:
        x = intersect(lead_in['start'], unit(direction(lead_in)), first['o'], first['d']) if lead_in else None
        if x and x[1] > 0.05 and math.dist(x[0], entry) < 2.5:
            pts.append(x[0])
            trim_in = True
        elif math.dist(entry, foot(entry, first)) > 0.0005:
            jog_in = entry
            pts.append(foot(entry, first))
        else:
            pts.append(entry)
    for l1, l2 in zip(lines, lines[1:]):
        pts.append(intersect(l1['o'], l1['d'], l2['o'], l2['d'])[0])
    if kind == 'wave':
        pts.append(exit_)
    else:
        x = intersect(lead_out['end'], unit(direction(lead_out)), last['o'], last['d']) if lead_out else None
        if x and x[1] < -0.05 and math.dist(x[0], exit_) < 2.5:
            pts.append(x[0])
            trim_out = True
        elif math.dist(exit_, foot(exit_, last)) > 0.0005:
            pts.append(foot(exit_, last))
            jog_out = exit_
        else:
            pts.append(exit_)
    width = path[i0]['width']
    spacing = sorted(l['spacing'] for l in lines)[len(lines) // 2]
    return {
        'net': net, 'kind': kind, 'path': path, 'i0': i0, 'i1': i1,
        'lead_in': lead_in if trim_in else None, 'lead_out': lead_out if trim_out else None,
        'route': pts, 'jog_in': jog_in, 'jog_out': jog_out, 'width': width, 'radius': rm, 'spacing': spacing,
        'amp': max(l['amp'] for l in lines), 'side': lines[0]['side'],
        'radius_percent': 100 if kind == 'wave' else min(100, round(200 * rm / spacing)),
        'shift': 0.0,
    }


# ------------------------------------------------------------------------- layout

def item_key(e):
    return json.dumps(e.get('_src', e), sort_keys=True)


def plain(e):
    return {k: v for k, v in e.items() if k != '_src'}


def r6(p):
    return [round(p[0], 6), round(p[1], 6)]


def pattern_entry(m, target):
    """Layout entry for meander `m`: its baseline starts `shift` along the route."""
    route = [tuple(p) for p in m['route']]
    origin, k = along(route, m['shift'])
    baseline = [origin] + route[k + 1:]
    return {
        'net': m['net'], 'width': m['width'], 'baseline': [r6(p) for p in baseline],
        'layer': 'F.Cu', 'mode': 'TPM_SINGLE',
        'settings': {'initial_side': 'TPMS_RIGHT' if m['side'] > 0 else 'TPMS_LEFT',
                     'corner_style': 'TPCS_ROUNDED', 'corner_radius_percent': m['radius_percent'],
                     'max_amplitude': round(m['amp'], 6), 'min_amplitude': 0.1,
                     'min_spacing': round(m['spacing'], 6)},
        'target_mode': 'TPTM_LENGTH',
        'target_length': {'min': round(target - TOLERANCE_MM, 6), 'opt': round(target, 6),
                          'max': round(target + TOLERANCE_MM, 6)},
        'override_custom_rules': True,
    }, (origin, k)


def build_layout(src, meanders, targets, patterns=None):
    """`src` with the meanders replaced by baselines and tuning patterns. `patterns`
    (net -> entry) overrides the entries built from the meanders."""
    layout = copy.deepcopy(src)
    remove, add, entries = set(), [], []
    for m in meanders:
        path = m['path']
        for e in path[m['i0']:m['i1'] + 1]:
            remove.add(item_key(e))
        entry, (origin, k) = pattern_entry(m, targets[m['net']])
        if patterns and m['net'] in patterns:
            entry = patterns[m['net']]
        near = path[m['i0'] - 1] if m['i0'] and 'mid' not in path[m['i0'] - 1] else \
            next(e for e in path if 'mid' not in e)
        base = {key: v for key, v in plain(near).items() if key not in ('start', 'end')}
        base['width'] = m['width']
        route = [tuple(p) for p in m['route']]
        pieces = []
        if m['lead_in']:
            remove.add(item_key(m['lead_in']))
            pieces.append((m['lead_in']['start'], route[0]))
        if m['jog_in']:
            pieces.append((m['jog_in'], route[0]))
        # the route up to the pattern's origin stays a track; the pattern draws the rest
        head = route[:k + 1] + [origin]
        pieces += list(zip(head, head[1:]))
        if m['jog_out']:
            pieces.append((route[-1], m['jog_out']))
        if m['lead_out']:
            remove.add(item_key(m['lead_out']))
            pieces.append((route[-1], m['lead_out']['end']))
        for a, b in pieces:
            if math.dist(a, b) > 0.0005:
                add.append({**base, 'start': r6(a), 'end': r6(b)})
        entries.append(entry)
    for section in ('tracks', 'arcs'):
        d = layout[section].get('defaults', {})
        layout[section]['items'] = [i for i in layout[section]['items']
                                    if item_key(merge(d, i)) not in remove]
    tracks = [merge(layout['tracks'].get('defaults', {}), i) for i in layout['tracks']['items']] + add
    layout['tracks'] = with_defaults(sorted(tracks, key=item_order))
    # zone fills on the meanders' layer are filled again around the new meanders
    for z in layout['zones']['items']:
        if 'F.Cu' in merge(layout['zones'].get('defaults', {}), z).get('layers', []):
            z.pop('filled_polygons', None)
    layout[tuning.SECTION] = with_defaults(sorted(entries, key=item_order))
    return layout


# -------------------------------------------------------------------------- phase

def up_crossings(elems, route, hyst=0.05):
    """Positions along `route` where the path crosses it upwards (from - to +)."""
    out, state = [], 0
    total = polyline_len(route)
    for e in elems:
        for p in sample(e):
            best = None
            acc = 0.0
            for a, b in zip(route, route[1:]):
                L = math.dist(a, b)
                d = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
                s = (p[0] - a[0]) * d[0] + (p[1] - a[1]) * d[1]
                sc = min(max(s, 0), L)
                dist = math.dist(p, (a[0] + sc * d[0], a[1] + sc * d[1]))
                if best is None or dist < best[0]:
                    best = (dist, acc + s, lateral(p, a, d))
                acc += L
            s, lat = best[1], best[2]
            if s < -0.01 or s > total + 0.01:
                continue
            if lat < -hyst:
                state = -1
            elif lat > hyst and state == -1:
                out.append(s)
                state = 1
    return out


def phase_shift(orig, gen, period):
    """Mean offset (orig - gen) of the legs, modulo the period, in [0, period)."""
    if not orig or not gen:
        return None
    xs = ys = 0.0
    for g in gen:
        o = min(orig, key=lambda c: abs(c - g))
        a = 2 * math.pi * (o - g) / period
        xs, ys = xs + math.cos(a), ys + math.sin(a)
    return (math.atan2(ys, xs) / (2 * math.pi) * period) % period


def board_paths(board_text, nets):
    """F.Cu path of each net in a board file, as elements."""
    els = collections.defaultdict(list)
    for m in re.finditer(r'\n\t\((segment|arc)\n(.*?)\n\t\)', board_text, re.S):
        b = m.group(2)
        net = re.search(r'\(net "([^"]*)"\)', b)
        if not net or net.group(1) not in nets or '(layer "F.Cu")' not in b:
            continue
        e = {k: [float(v) for v in re.search(r'\(%s ([-\d.]+) ([-\d.]+)\)' % k, b).groups()]
             for k in ('start', 'mid', 'end') if f'({k} ' in b}
        if elem_len(e) > 1e-4:  # KiCad leaves nm-long tracks between some meanders
            els[net.group(1)].append(e)
    return {n: max(chain(v), key=len) for n, v in els.items()}


def align(meanders, board_text):
    """Move each pattern's start so its legs fall where the drawn meander's did."""
    gen = board_paths(board_text, {m['net'] for m in meanders})
    eps = 0.03
    for m in meanders:
        route = [tuple(p) for p in m['route']]
        oc = up_crossings(m['path'], route)
        gc = up_crossings(same_way(gen.get(m['net'], []), m['path']), route)
        period = 2 * m['spacing']
        d = phase_shift(oc, gc, period)
        if d is None:
            continue
        same = 0.0 if (d < eps or d > period - eps) else d
        flip = (d - period / 2) % period
        flip = 0.0 if (flip < eps or flip > period - eps) else flip
        if same <= flip:
            m['shift'] += same
        else:
            m['shift'] += flip
            m['side'] = -m['side']
        m['shift'] = min(m['shift'], polyline_len(route) / 2)


def same_way(path, ref):
    """`path` running from the end nearer to the start of `ref`."""
    if path and math.dist(path[-1]['end'], ref[0]['start']) < math.dist(path[0]['start'], ref[0]['start']):
        return [oriented(e, True) for e in reversed(path)]
    return path


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--layout', default=api.DEFAULT_LAYOUT)
    ap.add_argument('--board', default=os.path.join(api.PROJECT_DIR, api.NAME + '.kicad_pcb'),
                    help='board to measure the target lengths on')
    ap.add_argument('--nets', default=r'/D(IN|OUT)\d+', help='nets to convert (regular expression)')
    ap.add_argument('-o', '--output', help='default: overwrite --layout')
    ap.add_argument('--kicad-cli', help='kicad-cli from KiCad 11 (default: $KICAD_CLI or PATH)')
    args = ap.parse_args()
    kicad_cli = api.find_kicad_cli(args.kicad_cli)
    with open(args.layout, encoding='utf-8') as f:
        src = json.load(f)
    if tuning.entries(src):
        raise SystemExit('the layout already has tuning patterns')

    els = collections.defaultdict(list)
    for section in ('tracks', 'arcs'):
        for e in src[section]['items']:
            e = merge(src[section].get('defaults', {}), e)
            if e['layer'] == 'F.Cu' and re.fullmatch(args.nets, e.get('net', '')):
                els[e['net']].append(e)
    meanders = []
    for net in sorted(els, key=lambda n: (re.sub(r'\d', '', n), int(re.sub(r'\D', '', n) or 0))):
        paths = chain(els[net])
        found = [m for m in (analyze(net, p) for p in paths) if m]
        if len(found) > 1 or (found and len(paths) > 1):
            raise SystemExit(f'{net}: more than one F.Cu path; convert it by hand')
        meanders += found
    print(f'{len(meanders)} meanders: ' + ', '.join(f"{m['net']} ({m['kind']})" for m in meanders))

    # target: the net's length as KiCad measures it on the board
    measured = tuning.drc_lengths_mm(args.board, {m['net'] for m in meanders}, kicad_cli)
    missing = [m['net'] for m in meanders if m['net'] not in measured]
    if missing:
        raise SystemExit('no measured length for ' + ', '.join(missing))
    targets = {m['net']: measured[m['net']] for m in meanders}

    with tempfile.TemporaryDirectory(prefix='convert-meanders-') as tmp:
        for rnd in range(2):
            layout = build_layout(src, meanders, targets)
            board, _ = generate(layout, os.path.join(tmp, f'align{rnd}'), kicad_cli)
            with open(board, encoding='utf-8') as f:
                align(meanders, f.read())
            print(f'alignment {rnd + 1}: ' + ', '.join(
                f"{m['net']} +{m['shift']:.3f}" for m in meanders if m['shift']))
    layout = build_layout(src, meanders, targets)
    errors = tune(layout, kicad_cli, quiet=True)
    off = {n: e for n, e in errors.items() if abs(e) > tuning.LENGTH_TOLERANCE_MM}
    if off:
        raise SystemExit('not tuned: ' + ', '.join(f'{n} ({e * 1000:+.1f} um)' for n, e in off.items()))
    # KiCad redraws the tracks next to each pattern in its own way (straight pieces
    # merged, some turned round) and settles a few pattern settings: write the layout
    # as the extractor reads it back from the generated board, which the generator
    # then reproduces exactly.
    out = args.output or args.layout
    with tempfile.TemporaryDirectory(prefix='convert-meanders-') as tmp:
        board, _ = generate(layout, os.path.join(tmp, 'board'), kicad_cli)
        subprocess.run([sys.executable, os.path.join(HERE, 'extract_layout.py'), board,
                        '-o', out, '--kicad-cli', kicad_cli], check=True)


if __name__ == '__main__':
    main()
