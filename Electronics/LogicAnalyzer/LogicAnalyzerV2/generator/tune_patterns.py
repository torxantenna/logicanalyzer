#!/usr/bin/env python3
"""Set each tuning pattern's maximum amplitude so that its net comes out at the target
length, by generating the board and measuring the nets with KiCad's DRC.

KiCad's tuner meanders the baseline at up to the maximum amplitude and then lowers it to
reach the target. That works with little headroom, but with more KiCad drops meanders
from its sums and not from the board, and reports a net as tuned that is longer. So the
amplitude has to be the one at which the meanders that fit give the target length. The
length jumps where a meander appears or changes shape; if the target sits in a jump, the
pattern's spacing is made 1 % smaller and the search starts again for that pattern.

Patterns avoid the copper of patterns created before them, so all patterns are tuned
together, in the order the generator creates them. A round generates the whole board
(about 10 s); most layouts need 5 to 25 rounds.

Usage:
    python3 generator/tune_patterns.py [--layout board_layout.json] [--rounds 30]
"""
import argparse
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import board_api as api  # noqa: E402
import tuning  # noqa: E402
from extract_layout import dumps_layout, with_defaults  # noqa: E402
from generate_board import generate  # noqa: E402

TOLERANCE_MM = 0.001  # tighter than the generator's check, so it passes with margin
NUDGE = 0.99


def pattern_items(layout):
    """The tuning pattern entries with their section's defaults merged in."""
    return tuning.entries(layout)


def set_items(layout, items):
    layout[tuning.SECTION] = with_defaults(items)


def tune(layout, kicad_cli, rounds=30, quiet=False):
    """Tune `layout` in place (left as it is if every net is on target already).
    Returns {net: length error in mm} of the last round."""
    original = layout.get(tuning.SECTION)
    items = pattern_items(layout)
    before = json.dumps(items)
    hist = [[] for _ in items]
    errors = {}
    with tempfile.TemporaryDirectory(prefix='tune-patterns-') as tmp:
        for rnd in range(rounds):
            set_items(layout, json.loads(json.dumps(items)))
            _, report = _quiet(quiet, generate, layout, os.path.join(tmp, 'board'), kicad_cli)
            errors = {net: got - target for net, target, got in report}
            line = []
            for k, entry in enumerate(items):
                err = errors[entry['net']]
                if abs(err) <= TOLERANCE_MM:
                    continue
                s = entry['settings']
                a = s['max_amplitude']
                hist[k].append((a, err))
                new = _next_amplitude(hist[k], a)
                if new is None:  # the target is inside a jump
                    s['min_spacing'] = round(s['min_spacing'] * NUDGE, 6)
                    hist[k] = []
                    line.append(f"{entry['net']}: spacing -> {s['min_spacing']:.4f}")
                    continue
                s['max_amplitude'] = round(max(0.14, min(new, a + 0.3)), 6)
                line.append(f"{entry['net']}: {err * 1000:+.1f} um at {a:.6f} -> {s['max_amplitude']:.6f}")
            off = sum(1 for e in errors.values() if abs(e) > TOLERANCE_MM)
            print(f'round {rnd + 1}: {off} of {len(items)} off' + ('; ' + '; '.join(line) if line else ''),
                  flush=True)
            if not off:
                break
    if json.dumps(items) == before:
        layout[tuning.SECTION] = original
    else:
        set_items(layout, items)
    return errors


def _next_amplitude(hist, a):
    lows = [h for h in hist if h[1] < 0]
    highs = [h for h in hist if h[1] > 0]
    lo = max(lows, default=None)
    hi = min((h for h in highs if lo is None or h[0] > lo[0]), default=None)
    if lo and hi:
        if hi[0] - lo[0] < 2e-6:  # 2 nm apart: a jump, not a slope
            return None
        # secant, kept inside the bracket
        x = lo[0] + (hi[0] - lo[0]) * (-lo[1]) / (hi[1] - lo[1])
        return min(max(x, lo[0] + 0.1 * (hi[0] - lo[0])), hi[0] - 0.1 * (hi[0] - lo[0]))
    if lo:
        below = sorted(lows)[-2:]
        if len(below) == 2 and below[1][0] != below[0][0]:
            k = (below[1][1] - below[0][1]) / (below[1][0] - below[0][0])
            if k > 0.5:
                return below[1][0] - below[1][1] / k
        return a + 0.02
    return a - 0.03


class _quiet_stdout:
    def write(self, *_):
        pass

    def flush(self):
        pass


def _quiet(quiet, fn, *args):
    if not quiet:
        return fn(*args)
    old, sys.stdout = sys.stdout, _quiet_stdout()
    try:
        return fn(*args)
    finally:
        sys.stdout = old


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--layout', default=api.DEFAULT_LAYOUT)
    ap.add_argument('--kicad-cli', help='kicad-cli from KiCad 11 (default: $KICAD_CLI or PATH)')
    ap.add_argument('--rounds', type=int, default=30)
    args = ap.parse_args()
    with open(args.layout, encoding='utf-8') as f:
        layout = json.load(f)
    if not tuning.entries(layout):
        raise SystemExit('the layout has no tuning patterns')
    errors = tune(layout, api.find_kicad_cli(args.kicad_cli), args.rounds, quiet=True)
    with open(args.layout, 'w', encoding='utf-8', newline='\n') as f:
        f.write(dumps_layout(layout))
    off = {n: e for n, e in errors.items() if abs(e) > TOLERANCE_MM}
    print(f'Wrote {os.path.relpath(args.layout)}')
    if off:
        raise SystemExit('not tuned: ' + ', '.join(f'{n} ({e * 1000:+.1f} um)' for n, e in off.items()))


if __name__ == '__main__':
    main()
