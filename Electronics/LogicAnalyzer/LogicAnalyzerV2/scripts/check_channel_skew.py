#!/usr/bin/env python3
"""Check that all 24 capture channels arrive at the Pico at (nearly) the same time.

Each channel runs J2 -> DINn track -> TXU0104 (An -> BnY) -> DOUTn track -> Pico GPIO.
What matters for capture is the end-to-end track length of each channel, so this
script adds the DIN and DOUT track lengths of every channel and checks how far apart
the channels are. It does not care how long the tracks are, only how much they
differ from each other.

This replaces the per-group JITX `timing-difference` constraints (every DIN line
within 50 ps of DIN13, every DOUT line within 50 ps of DOUT13) with one check on
whole channels: by default every channel must be within +/-50 ps of the middle of
the group, i.e. the spread between the fastest and slowest channel must be at most
100 ps.

For scale: the TXU0104 itself is specified (SCES937B) with up to 3 ns output skew
between channels of one device for 5 V -> 3.3 V, and 0.5-10 ns A->B propagation delay
with no skew limit between devices. Track matching is a small part of the total.

Lengths come from KiCad itself (via `kicad-cli pcb drc`), so they match what KiCad's
DRC and length tuner report, including via lengths through the stackup.

Usage:
    python3 scripts/check_channel_skew.py [board.kicad_pcb] [--budget-ps 100]

Exit status is 0 if the spread is within budget, 1 if not, 2 on errors.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BOARD = os.path.join(HERE, '..', 'LogicAnalyzerV2.kicad_pcb')

# TXU0104 (TSSOP-14): data input An on pad 2..5, output BnY on pad 13..10
TXU0104_A_TO_B = {'2': '13', '3': '12', '4': '11', '5': '10'}
SHIFTER_VALUE = 'TXU0104PWR'

# Rule that every data net violates, so KiCad's DRC report lists each net's length.
PROBE_RULES = """(version 1)
(rule "length probe"
\t(condition "A.NetClass == 'DataIn' || A.NetClass == 'DataOut'")
\t(constraint length (max 0.001mm)))
"""


def block_end(s, i):
    """Index just past the s-expression starting at s[i] == '('."""
    depth = 0
    while True:
        c = s[i]
        if c == '"':
            i += 1
            while s[i] != '"':
                i += 2 if s[i] == '\\' else 1
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1


def channel_pairs(board_text):
    """[(din_net, dout_net, shifter_ref)] for every TXU0104 channel, from the board's pads."""
    pairs = []
    for m in re.finditer(r'\n\t\(footprint "', board_text):
        start = m.start() + 2
        fp = board_text[start:block_end(board_text, start)]
        if f'(property "Value" "{SHIFTER_VALUE}"' not in fp:
            continue
        ref = re.search(r'\(property "Reference" "([^"]+)"', fp).group(1)
        pad_net = {}
        for pm in re.finditer(r'\(pad "([^"]+)"', fp):
            pad = fp[pm.start():block_end(fp, pm.start())]
            # KiCad 8: (net 16 "/DIN1"); KiCad 9 and later drop the net number: (net "/DIN1")
            net = re.search(r'\(net (?:\d+ )?"([^"]*)"\)', pad)
            if net:
                pad_net[pm.group(1)] = net.group(1)
        for a, b in TXU0104_A_TO_B.items():
            if a in pad_net and b in pad_net:
                pairs.append((pad_net[a], pad_net[b], ref))
    return pairs


def net_lengths(board, kicad_cli):
    """{net name: routed length in mm}, measured by KiCad's DRC engine."""
    project = os.path.splitext(board)[0] + '.kicad_pro'
    with tempfile.TemporaryDirectory() as tmp:
        name = os.path.splitext(os.path.basename(board))[0]
        shutil.copy(board, os.path.join(tmp, name + '.kicad_pcb'))
        if os.path.exists(project):
            shutil.copy(project, os.path.join(tmp, name + '.kicad_pro'))  # net classes live here
        with open(os.path.join(tmp, name + '.kicad_dru'), 'w') as f:
            f.write(PROBE_RULES)
        report = os.path.join(tmp, 'drc.json')
        run = subprocess.run([kicad_cli, 'pcb', 'drc', '--format', 'json', '--units', 'mm',
                              '-o', report, os.path.join(tmp, name + '.kicad_pcb')],
                             capture_output=True, text=True)
        if not os.path.exists(report):
            sys.exit(f'kicad-cli DRC failed:\n{run.stdout}\n{run.stderr}')
        data = json.load(open(report))
    lengths = {}
    for v in data.get('violations', []):
        if v.get('type') != 'length_out_of_range':
            continue
        actual = re.search(r'actual ([\d.]+) mm', v['description'])
        net = next((m.group(1) for item in v['items']
                    for m in [re.search(r'\[([^\]]+)\]', item['description'])] if m), None)
        if actual and net:
            lengths[net] = float(actual.group(1))
    return lengths


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('board', nargs='?', default=DEFAULT_BOARD)
    ap.add_argument('--budget-ps', type=float, default=100.0,
                    help='max spread between fastest and slowest channel (default 100 ps = +/-50 ps)')
    ap.add_argument('--velocity', type=float, default=0.19,
                    help='propagation velocity in mm/ps (default 0.19, the value used in the JITX design)')
    ap.add_argument('--sample-rate', type=float, default=400e6,
                    help='capture sample rate in samples/s, for context (default 400e6)')
    ap.add_argument('--kicad-cli', default=os.environ.get('KICAD_CLI', 'kicad-cli'))
    args = ap.parse_args()

    if not shutil.which(args.kicad_cli):
        sys.exit(f'{args.kicad_cli} not found; install KiCad 8+ or pass --kicad-cli / set KICAD_CLI')
    board = os.path.abspath(args.board)
    pairs = channel_pairs(open(board, encoding='utf-8').read())
    lengths = net_lengths(board, args.kicad_cli)

    rows, problems = [], []
    for din, dout, ref in pairs:
        if not (din.startswith('/DIN') and dout.startswith('/DOUT')):
            continue
        if din not in lengths or dout not in lengths:
            problems.append(f'{din}/{dout}: no routed length found (unrouted?)')
            continue
        if din[4:] != dout[5:]:
            problems.append(f'note: {din} feeds {dout} through {ref} (channel numbers differ)')
        rows.append((din[4:], din, dout, ref, lengths[din], lengths[dout]))
    if len(rows) != 24:
        problems.append(f'expected 24 channels, found {len(rows)}')
    if not rows:
        print('\n'.join(problems)); return 2

    v = args.velocity
    totals = [r[4] + r[5] for r in rows]
    lo, hi = min(totals), max(totals)
    mid = (lo + hi) / 2
    budget_mm = args.budget_ps * v
    period_ps = 1e12 / args.sample_rate

    print(f'{"ch":>3} {"shifter":7} {"DIN mm":>7} {"DOUT mm":>8} {"total mm":>9} {"vs middle":>10}')
    for (ch, din, dout, ref, ld, lo_), t in sorted(zip(rows, totals), key=lambda x: int(x[0][0])):
        print(f'{ch:>3} {ref + " ":7} {ld:7.2f} {lo_:8.2f} {t:9.2f} {(t - mid) / v:+8.0f} ps')
    spread = hi - lo
    print(f'\nspread: {spread:.2f} mm = {spread / v:.0f} ps at {v} mm/ps '
          f'({spread / v / period_ps:.1%} of the {period_ps / 1000:.2f} ns sample period at {args.sample_rate / 1e6:.0f} MS/s)')
    print(f'budget: {args.budget_ps:.0f} ps = {budget_mm:.2f} mm (every channel within +/-{args.budget_ps / 2:.0f} ps of the middle)')
    for p in problems:
        print(p)
    if spread <= budget_mm:
        print('PASS')
        return 0
    # Tuning can only add length, so bring the short channels up towards the longest one.
    print(f'FAIL by {spread - budget_mm:.2f} mm ({(spread - budget_mm) / v:.0f} ps). '
          f'To fix by lengthening, these channels need at least:')
    for (ch, din, dout, ref, ld, lo_), t in sorted(zip(rows, totals), key=lambda x: x[1]):
        if t < hi - budget_mm:
            print(f'  ch {ch:>2}: +{hi - budget_mm - t:.2f} mm (on {din} or {dout})')
    return 1


if __name__ == '__main__':
    sys.exit(main())
