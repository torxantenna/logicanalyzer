#!/usr/bin/env python3
"""Compare this project's outputs between two KiCad versions or two revisions.

Exports everything used to check a KiCad migration with a reference kicad-cli and
project, does the same with a new kicad-cli and project, and compares:

- Gerbers and drill files by geometry, not text: every flash, draw, arc and region,
  with aperture numbers resolved, so reordering, renumbering, dates and changed file
  extensions (KiCad 9 renamed the inner layers .g2/.g3 to .g1/.g2) don't count.
  Small coordinate differences, such as arc endpoint rounding, are matched within
  --tolerance-mm and reported with the largest deviation. What still differs is
  measured by area with `kicad-cli gerber diff` when either kicad-cli has it
  (KiCad 11 and later).
- The netlist (components with all fields, nets, library parts), BOM and placement.
- ERC and DRC: violation counts by type, plus violations that appear or disappear,
  matched by the UUIDs of the items involved (the wording changes between versions).
- The channel-skew report from check_channel_skew.py.

A project is a folder or git:<revision>, which takes this project folder as it was
at that revision. Examples:

    # KiCad 8 output of the last KiCad 8 commit against KiCad 11 on the working tree
    python3 scripts/compare_kicad_versions.py \\
        --ref git:1b52ed2 --ref-cli /usr/bin/kicad-cli --new-cli ~/kicad11/kicad-cli

    # Two KiCad 11 builds on the same files
    python3 scripts/compare_kicad_versions.py --ref-cli kicad-cli-rc1 --new-cli kicad-cli

A kicad-cli may be a command with arguments, e.g. "kicad.AppImage kicad-cli".
Exit status: 0 if everything matches within tolerance, 1 if something differs,
2 if an export failed or the arguments are wrong.
"""
import argparse
import collections
import csv
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
NAME = 'LogicAnalyzerV2'
# Every layer with content on this board, plotted with fixed options
ALL_LAYERS = ('F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.Paste,B.Paste,F.SilkS,B.SilkS,'
              'Edge.Cuts,F.CrtYd,B.CrtYd,F.Fab,B.Fab,User.1')
BOM_FIELDS = 'Reference,Value,Footprint,${QUANTITY},${DNP}'
AREA_EPS = 1e-6  # mm²: area differences below this are rounding


# --------------------------------------------------------------------------- setup

def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(2)


def fetch_project(spec, dest):
    """Copy the project folder, or extract it from git, into dest."""
    if spec.startswith('git:'):
        rev = spec[4:]
        # run in the project folder, "." is this folder at that revision
        run = subprocess.run(['git', 'archive', '--format=tar', rev, '.'], cwd=PROJECT_DIR, capture_output=True)
        if run.returncode:
            die(f'git archive {rev} failed: {run.stderr.decode(errors="replace").strip()}')
        os.makedirs(dest)
        with tarfile.open(fileobj=io.BytesIO(run.stdout)) as tar:
            tar.extractall(dest)
    else:
        shutil.copytree(spec, dest, ignore=shutil.ignore_patterns(
            '.history', '.history_old*', '*-backups', '*.kicad_prl', 'fp-info-cache', '*.lck'))
    if not os.path.exists(os.path.join(dest, NAME + '.kicad_pcb')):
        die(f'{spec}: no {NAME}.kicad_pcb')


def cli_executable(cli, tmp, tag):
    """A single executable for cli, wrapping commands that have arguments."""
    parts = shlex.split(cli)
    if not parts or not shutil.which(parts[0]):
        die(f'kicad-cli not found: {cli}')
    if len(parts) == 1:
        return shutil.which(parts[0])
    wrapper = os.path.join(tmp, f'kicad-cli-{tag}')
    with open(wrapper, 'w') as f:
        f.write('#!/bin/sh\nexec ' + ' '.join(shlex.quote(p) for p in parts) + ' "$@"\n')
    os.chmod(wrapper, 0o755)
    return wrapper


def cli_version(cli):
    run = subprocess.run([cli, 'version'], capture_output=True, text=True)
    return run.stdout.strip().splitlines()[-1] if run.stdout.strip() else '?'


def export_all(cli, proj, out):
    """Run every check and export; returns the commands that failed."""
    sch, pcb = os.path.join(proj, NAME + '.kicad_sch'), os.path.join(proj, NAME + '.kicad_pcb')
    o = lambda *p: os.path.join(out, *p)
    for d in ('reports', 'net', 'bom', 'pos', 'drill', 'gerbers_stored', 'gerbers_all'):
        os.makedirs(o(d), exist_ok=True)
    jobs = [
        ['sch', 'erc', '--format', 'json', '--severity-all', '--units', 'mm', '-o', o('reports', 'erc.json'), sch],
        ['sch', 'export', 'netlist', '--format', 'kicadxml', '-o', o('net', 'net.xml'), sch],
        ['sch', 'export', 'bom', '--fields', BOM_FIELDS, '-o', o('bom', 'bom.csv'), sch],
        ['pcb', 'drc', '--format', 'json', '--severity-all', '--schematic-parity', '--units', 'mm',
         '-o', o('reports', 'drc.json'), pcb],
        ['pcb', 'export', 'gerbers', '--board-plot-params', '-o', o('gerbers_stored') + os.sep, pcb],
        ['pcb', 'export', 'gerbers', '--no-x2', '--no-netlist', '--subtract-soldermask', '-l', ALL_LAYERS,
         '-o', o('gerbers_all') + os.sep, pcb],
        ['pcb', 'export', 'drill', '--format', 'excellon', '--excellon-separate-th', '--generate-map',
         '--map-format', 'gerberx2', '--excellon-units', 'mm', '-o', o('drill') + os.sep, pcb],
        ['pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both',
         '-o', o('pos', 'pos.csv'), pcb],
    ]
    failed = []
    with open(o('log.txt'), 'w') as log:
        for args in jobs:
            run = subprocess.run([cli] + args, cwd=proj, capture_output=True, text=True)
            log.write(f'+ kicad-cli {" ".join(args)}\n{run.stdout}{run.stderr}exit {run.returncode}\n')
            if run.returncode:
                failed.append(' '.join(args[:3]))
    return failed


# --------------------------------------------------------------------------- Gerber geometry

def parse_gerber(path):
    """Multiset of primitives in nanometres, with apertures resolved to their definitions."""
    txt = open(path, encoding='utf-8', errors='replace').read()
    aps, macros, prims = {}, {}, collections.Counter()
    decimals, unit_nm = 6, 1e6  # from %FS and %MO: digits after the point, nm per unit
    polarity, interp, cur = 'D', 'G01', None
    x = y = 0
    region = contour = None

    def coord(v):
        return int(round(int(v) * unit_nm / 10 ** decimals))

    def close_contour():
        if contour and len(contour) > 1:
            region.append(tuple(contour))

    for m in re.finditer(r'%([^%]*)%|([^%*]*)\*', txt):
        ext, s = m.group(1), m.group(2)
        if ext is not None:
            ext = ext.strip()
            if ext.startswith('AM'):
                name, _, body = ext[2:].partition('*')
                macros[name] = re.sub(r'\s+', '', body)
            elif ext.startswith('ADD'):
                a = re.match(r'ADD(\d+)([^*]*)\*', ext)
                tmpl = a.group(2)
                aps[a.group(1)] = (tmpl, macros.get(tmpl.split(',')[0], ''))
            elif ext.startswith('FS'):
                decimals = int(re.search(r'X(\d)(\d)', ext).group(2))
            elif ext.startswith('MO'):
                unit_nm = 1e6 if 'MM' in ext else 25.4e6
            elif ext.startswith('LP'):
                polarity = ext[2]
            continue
        s = s.strip()
        if not s or s.startswith('G04') or s in ('M02', 'G75', 'G74'):
            continue
        for g in re.findall(r'G0[123]', s):
            interp = g
        if s.startswith('G36'):
            region, contour = [], None
            continue
        if s.startswith('G37'):
            close_contour()
            prims[('region', polarity, canonical_region(region))] += 1
            region = contour = None
            continue
        d = re.fullmatch(r'(?:G0[123])?D(\d+)', s)
        if d and int(d.group(1)) >= 10:
            cur = d.group(1)
            continue
        op = re.fullmatch(r'(?:G0[123])?(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0?([123])', s)
        if not op:
            continue
        nx = coord(op.group(1)) if op.group(1) else x
        ny = coord(op.group(2)) if op.group(2) else y
        i, j, code = coord(op.group(3) or 0), coord(op.group(4) or 0), op.group(5)
        if region is not None:
            if code == '2':
                close_contour()
                contour = [('M', nx, ny)]
            elif code == '1':
                contour.append(('L', nx, ny) if interp == 'G01' else ('A', interp, nx, ny, x + i, y + j))
        elif code == '3':
            prims[('flash', polarity, aps.get(cur), (nx, ny))] += 1
        elif code == '1':
            if interp == 'G01':
                a, b = sorted([(x, y), (nx, ny)])
                prims[('line', polarity, aps.get(cur), a, b)] += 1
            else:  # direction-independent: a clockwise arc s->e is the anticlockwise arc e->s
                s0, e0, c0 = (x, y), (nx, ny), (x + i, y + j)
                if interp == 'G02':
                    s0, e0 = e0, s0
                prims[('arc', polarity, aps.get(cur), s0, e0, c0)] += 1
        x, y = nx, ny
    return prims


def canonical_region(contours):
    """Contours independent of start vertex and direction (straight-sided contours only)."""
    out = []
    for c in contours:
        if all(p[0] in ('M', 'L') for p in c):
            pts = [p[1:3] for p in c]
            if len(pts) > 1 and pts[0] == pts[-1]:
                pts = pts[:-1]
            best = None
            for seq in (pts, pts[::-1]):
                k = seq.index(min(seq))
                r = tuple(seq[k:] + seq[:k])
                best = r if best is None or r < best else best
            out.append(('poly', best))
        else:
            out.append(('mixed', tuple(c)))
    return tuple(sorted(out))


def prim_points(p):
    """Coordinates that must agree for two non-region primitives to match."""
    if p[0] == 'flash':
        return [p[3]]
    if p[0] == 'line':
        return [p[3], p[4]]
    return [p[3], p[4], p[5]]


def compare_prims(a, b, tol_nm):
    """(exact, near, worst deviation in nm, unmatched in a, unmatched in b)."""
    exact = sum((a & b).values())
    left, right = list((a - b).elements()), list((b - a).elements())
    groups = collections.defaultdict(list)
    for idx, p in enumerate(right):
        if p[0] != 'region':
            groups[p[:3]].append(idx)
    used, near, worst, unmatched_a = set(), 0, 0.0, []
    for p in left:
        best = None
        if p[0] != 'region':
            pa = prim_points(p)
            for idx in groups.get(p[:3], ()):
                if idx in used:
                    continue
                pb = prim_points(right[idx])
                orders = [pb, pb[::-1]] if p[0] == 'line' else [pb]
                dev = min(max(math.dist(u, v) for u, v in zip(pa, o)) for o in orders)
                if best is None or dev < best[0]:
                    best = (dev, idx)
        if best and best[0] <= tol_nm:
            used.add(best[1])
            near += 1
            worst = max(worst, best[0])
        else:
            unmatched_a.append(p)
    unmatched_b = [p for idx, p in enumerate(right) if idx not in used]
    return exact, near, worst, unmatched_a, unmatched_b


def describe(p):
    kinds = collections.Counter(q[0] for q in p)
    return ', '.join(f'{n} {k}' for k, n in sorted(kinds.items()))


def area_diff(clis, a, b):
    """(added, removed) area in mm² from kicad-cli gerber diff, or None if no cli has it."""
    for cli in clis:
        run = subprocess.run([cli, 'gerber', 'diff', '--no-align', '--format', 'json', a, b],
                             capture_output=True, text=True)
        out = run.stdout
        if '{' in out:
            try:
                d = json.loads(out[out.index('{'):])
                return d['additions']['area'], d['removals']['area']
            except (ValueError, KeyError):
                pass
    return None


def parse_drill(path):
    """Multiset of (tool diameter mm, plating, hit or slot in nm) from a decimal Excellon file."""
    tools, cur, attr, scale, hits = {}, None, '', 1e6, collections.Counter()
    plating = ''  # from the file's TF.FileFunction, e.g. "Plated,PTH"
    for line in open(path, encoding='utf-8', errors='replace'):
        line = line.strip()
        if line.startswith('; #@! TF.FileFunction'):
            f = line.split(',')[1:]
            plating = ','.join([f[0], f[-1]]) if f and f[0] in ('Plated', 'NonPlated') else ''
        elif line.startswith('; #@! TA.AperFunction'):
            # Up to 11.0.0-rc1, KiCad repeats the plating on each tool ("Plated,PTH,ViaDrill");
            # later builds write only the function ("ViaDrill") and leave plating to the file.
            f = line.split(',')[1:]
            attr = ','.join(f) if f and f[0] in ('Plated', 'NonPlated') else ','.join([plating] + f)
        elif line == 'INCH' or line.startswith('INCH,'):
            scale = 25.4e6
        elif m := re.fullmatch(r'T(\d+)C([\d.]+)', line):
            tools[m.group(1)] = (round(float(m.group(2)) * scale / 1e6, 4), attr)
        elif m := re.fullmatch(r'T(\d+)', line):
            cur = m.group(1)
        elif m := re.fullmatch(r'X(-?[\d.]+)Y(-?[\d.]+)(?:G85X(-?[\d.]+)Y(-?[\d.]+))?', line):
            pts = tuple(int(round(float(v) * scale)) for v in m.groups() if v is not None)
            hits[(tools.get(cur), pts)] += 1
        elif re.match(r'(G0[01]|M1[56])', line):
            hits[(tools.get(cur), line)] += 1
    return hits


def layer_key(filename):
    base = filename[len(NAME) + 1:] if filename.startswith(NAME + '-') else filename
    return os.path.splitext(base)[0]


def compare_fab(ref_out, new_out, tol_nm, clis, report):
    same = True
    for sub, label in (('gerbers_all', 'all layers, fixed options'), ('drill', 'drill files and maps')):
        report.append(f'\n### Gerbers: {label}' if sub == 'gerbers_all' else f'\n### {label.capitalize()}')
        fa = {layer_key(f): f for f in os.listdir(os.path.join(ref_out, sub)) if not f.endswith('.gbrjob')}
        fb = {layer_key(f): f for f in os.listdir(os.path.join(new_out, sub)) if not f.endswith('.gbrjob')}
        for k in sorted(set(fa) | set(fb)):
            if k not in fa or k not in fb:
                report.append(f'- {k}: only in {"new" if k in fb else "reference"}')
                same = False
                continue
            pa, pb = os.path.join(ref_out, sub, fa[k]), os.path.join(new_out, sub, fb[k])
            if pa.endswith('.drl'):
                a, b = parse_drill(pa), parse_drill(pb)
                if a == b:
                    report.append(f'- {k}: identical ({sum(a.values())} holes)')
                else:
                    same = False
                    report.append(f'- {k}: DIFFERS, {sum((a - b).values())} holes only in reference, '
                                  f'{sum((b - a).values())} only in new')
                continue
            exact, near, worst, ua, ub = compare_prims(parse_gerber(pa), parse_gerber(pb), tol_nm)
            name = f'{k} ({fa[k]} -> {fb[k]})' if fa[k] != fb[k] else k
            area = area_diff(clis, pa, pb) if ua or ub else None
            if not exact and not near and not ua and not ub:
                report.append(f'- {name}: empty in both')
            elif not ua and not ub or area is not None and max(area) < AREA_EPS:
                extra = f', {near} within tolerance (largest shift {worst:.0f} nm)' if near else ''
                if ua or ub:  # e.g. a polygon with a hole, joined to its outline at another point
                    extra += (f', {describe(ua)} -> {describe(ub)} drawn differently '
                              f'with the same area')
                report.append(f'- {name}: same shapes, {exact} identical{extra}')
            else:
                same = False
                where = ('no kicad-cli with "gerber diff" for an area check' if area is None
                         else f'area +{area[0]:.6f}/-{area[1]:.6f} mm²')
                report.append(f'- {name}: DIFFERS: {exact} identical, {near} within tolerance; '
                              f'reference only: {describe(ua) or "none"}; new only: {describe(ub) or "none"}; '
                              f'{where}')
    sa = sorted(layer_key(f) for f in os.listdir(os.path.join(ref_out, 'gerbers_stored')))
    sb = sorted(layer_key(f) for f in os.listdir(os.path.join(new_out, 'gerbers_stored')))
    report.append('\n### Gerbers from the board\'s stored plot settings')
    if sa == sb:
        report.append(f'- same layers: {", ".join(sa)}')
    else:
        same = False
        report.append(f'- reference: {", ".join(sa)}\n- new: {", ".join(sb)}')
    return same


# --------------------------------------------------------------------------- other outputs

def load_netlist(path):
    root = ET.parse(path).getroot()
    comps = {}
    for c in root.find('components'):
        fields = c.find('fields')
        comps[c.get('ref')] = {
            'value': c.findtext('value'), 'footprint': c.findtext('footprint'),
            'datasheet': c.findtext('datasheet'),
            'fields': {f.get('name'): f.text or '' for f in (fields if fields is not None else [])}}
    nets = {n.get('name'): sorted((x.get('ref'), x.get('pin'), x.get('pinfunction') or '', x.get('pintype'))
                                  for x in n.findall('node'))
            for n in root.find('nets')}
    parts = {}
    for lp in root.find('libparts'):
        pins = lp.find('pins')
        parts[f'{lp.get("lib")}:{lp.get("part")}'] = sorted(
            (p.get('num'), p.get('name'), p.get('type')) for p in (pins if pins is not None else []))
    return {'components': comps, 'nets': nets, 'library parts': parts}


def strip_pad_suffix(nets):
    """KiCad 11 writes a node's pinfunction as <pin name>_<pad number>; drop that suffix."""
    def strip(func, pin):
        return func[:-len(pin) - 1] if func.endswith('_' + pin) else func
    return {name: sorted((ref, pin, strip(func, pin), kind) for ref, pin, func, kind in nodes)
            for name, nodes in nets.items()}


def compare_netlist(ref_out, new_out, report):
    a, b = (load_netlist(os.path.join(d, 'net', 'net.xml')) for d in (ref_out, new_out))
    report.append('\n### Netlist')
    same = True
    for k in a:
        if a[k] == b[k]:
            report.append(f'- {k}: identical ({len(a[k])})')
            continue
        ka, kb, note = a[k], b[k], ''
        if k == 'nets':  # ignore KiCad 11's pad-number suffix on pin names
            ka, kb = strip_pad_suffix(ka), strip_pad_suffix(kb)
            if ka != a[k] or kb != b[k]:
                note = ', ignoring the pad number KiCad 11 adds to pin names (GND -> GND_7)'
            if ka == kb:
                report.append(f'- {k}: same ({len(ka)}){note}')
                continue
        same = False
        diff = sorted(n for n in set(ka) | set(kb) if ka.get(n) != kb.get(n))
        report.append(f'- {k}: DIFFERS in {len(diff)} of {len(ka)}{note}: {", ".join(diff[:8])}')
        for n in diff[:3]:
            report.append(f'  - {n}: {json.dumps(ka.get(n))[:200]} -> {json.dumps(kb.get(n))[:200]}')
    return same


def compare_csv(ref_out, new_out, report):
    same = True
    report.append('\n### BOM and placement')
    for rel in ('bom/bom.csv', 'pos/pos.csv'):
        a, b = (list(csv.reader(open(os.path.join(d, rel), encoding='utf-8'))) for d in (ref_out, new_out))
        if a == b:
            report.append(f'- {rel}: identical ({len(a) - 1} rows)')
        else:
            same = False
            changed = [r for r in a if r not in b]
            report.append(f'- {rel}: DIFFERS, {len(changed)} of {len(a)} rows changed; header '
                          f'{"same" if a[:1] == b[:1] else f"{a[:1]} -> {b[:1]}"}')
    return same


def load_report(path):
    d = json.load(open(path))
    v = d.get('violations', []) + [x for s in d.get('sheets', []) for x in s.get('violations', [])]
    return d, v


def compare_rules(ref_out, new_out, report):
    same = True
    for kind in ('erc', 'drc'):
        (da, va), (db, vb) = (load_report(os.path.join(d, 'reports', kind + '.json')) for d in (ref_out, new_out))
        report.append(f'\n### {kind.upper()}')
        for extra in ('unconnected_items', 'schematic_parity'):
            if extra in da or extra in db:
                na, nb = len(da.get(extra, [])), len(db.get(extra, []))
                report.append(f'- {extra.replace("_", " ")}: {na} -> {nb}')
                same &= na == nb
        ca = collections.Counter((x['type'], x['severity'], bool(x.get('excluded'))) for x in va)
        cb = collections.Counter((x['type'], x['severity'], bool(x.get('excluded'))) for x in vb)
        for k in sorted(set(ca) | set(cb)):
            mark = '' if ca[k] == cb[k] else ' (changed)'
            report.append(f'- {k[0]} ({k[1]}{", excluded" if k[2] else ""}): {ca[k]} -> {cb[k]}{mark}')
            same &= ca[k] == cb[k]
        key = lambda x: (x['type'], tuple(sorted(i.get('uuid', i['description']) for i in x['items'])),
                         bool(x.get('excluded')))
        ka, kb = collections.Counter(map(key, va)), collections.Counter(map(key, vb))
        for label, src, other in (('only in new', vb, ka), ('only in reference', va, kb)):
            extra = [x for x in src if key(x) not in other]
            if extra and len(extra) < len(src):
                report.append(f'- {label}: {len(extra)}')
                for x in extra[:4]:
                    report.append(f'  - {x["type"]}: {x["description"]}: '
                                  f'{"; ".join(i["description"] for i in x["items"])}')
    return same


def skew(cli, proj, out):
    script = os.path.join(HERE, 'check_channel_skew.py')
    run = subprocess.run([sys.executable, script, os.path.join(proj, NAME + '.kicad_pcb'), '--kicad-cli', cli],
                         capture_output=True, text=True)
    text = run.stdout + run.stderr
    open(os.path.join(out, 'skew.txt'), 'w').write(text)
    lines = text.strip().splitlines() or ['no output']
    return next((l for l in lines if l.startswith('spread:')), lines[-1])


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ref', default=PROJECT_DIR, help='reference project: folder or git:<rev> (default: this folder)')
    ap.add_argument('--new', default=PROJECT_DIR, help='new project: folder or git:<rev> (default: this folder)')
    ap.add_argument('--ref-cli', required=True, help='kicad-cli for the reference project')
    ap.add_argument('--new-cli', required=True, help='kicad-cli for the new project')
    ap.add_argument('--tolerance-mm', type=float, default=0.0005,
                    help='largest coordinate shift still counted as the same shape (default 0.0005 mm)')
    ap.add_argument('--keep', metavar='DIR', help='keep the project copies and exports in DIR')
    args = ap.parse_args()

    tmp = args.keep or tempfile.mkdtemp(prefix='kicad-compare-')
    if args.keep and os.path.exists(tmp) and os.listdir(tmp):
        die(f'{tmp} is not empty')
    os.makedirs(tmp, exist_ok=True)
    try:
        clis, report, failed = {}, [], []
        for tag, spec, cli in (('ref', args.ref, args.ref_cli), ('new', args.new, args.new_cli)):
            clis[tag] = cli_executable(cli, tmp, tag)
            fetch_project(spec, os.path.join(tmp, tag + '-project'))
            report.append(f'{tag}: {spec}, kicad-cli {cli_version(clis[tag])}')
            print(f'exporting {tag} ...', file=sys.stderr)
            failed += [f'{tag}: {c}' for c in export_all(clis[tag], os.path.join(tmp, tag + '-project'),
                                                         os.path.join(tmp, tag + '-out'))]
        if failed:
            print('\n'.join(report + ['', 'export failed:'] + failed + [f'see the logs in {tmp}']))
            args.keep = args.keep or tmp
            return 2
        ref_out, new_out = os.path.join(tmp, 'ref-out'), os.path.join(tmp, 'new-out')
        results = {
            'fabrication': compare_fab(ref_out, new_out, args.tolerance_mm * 1e6,
                                       [clis['new'], clis['ref']], report),
            'netlist': compare_netlist(ref_out, new_out, report),
            'bom and placement': compare_csv(ref_out, new_out, report),
            'erc and drc': compare_rules(ref_out, new_out, report),
        }
        sk = {t: skew(clis[t], os.path.join(tmp, t + '-project'), os.path.join(tmp, t + '-out')) for t in clis}
        report.append(f'\n### Channel skew\n- reference: {sk["ref"]}\n- new: {sk["new"]}')
        results['channel skew'] = sk['ref'] == sk['new']
        report.append('\n### Summary')
        report += [f'- {k}: {"same" if v else "DIFFERS"}' for k, v in results.items()]
        if args.keep:
            report.append(f'\nexports kept in {tmp}')
        print('\n'.join(report))
        return 0 if all(results.values()) else 1
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
