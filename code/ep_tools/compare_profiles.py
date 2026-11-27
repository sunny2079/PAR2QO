"""Compare regenerated error profiles with released ones (RobDP).

Profiles are compared as multisets of (sel_true, sel_est) points: the
generator shuffles the condition combinations, and readers sort the points,
so line order carries no information.

  python3 ep_tools/compare_profiles.py --new DIR --ref DIR --q 1 [--ref_style par2qo|plain] [--keys a,b]

--new: a regenerated error_profile/ dir (<key>-q<q>-t0-50.txt)
--ref: the released dir; par2qo style names files <name>-q<q>-t0-50.txt,
       plain style (the RobDP backup before the rename) <name>.txt.
A key "x__y" (one of several querylets the released run wrote under the same
name x) is compared with x's file.
"""
import argparse
import collections
import math
import os
import sys


def load(path):
    pts = []
    with open(path) as f:
        for line in f:
            if line.strip():
                a, e = line.split()
                pts.append((float(a), float(e)))
    return pts


def rel(a, b):
    if a == b:
        return 0.0
    return abs(math.log(a / b)) if a > 0 and b > 0 else math.inf


def compare(new, ref):
    r = {'n_new': len(new), 'n_ref': len(ref)}
    r['exact'] = collections.Counter(new) == collections.Counter(ref)
    an, ar = sorted(a for a, _ in new), sorted(a for a, _ in ref)
    en, er = sorted(e for _, e in new), sorted(e for _, e in ref)
    r['act_equal'] = an == ar
    r['act_maxlog'] = max((rel(x, y) for x, y in zip(an, ar)), default=0.0) if len(an) == len(ar) else None
    r['est_equal'] = en == er
    r['est_maxlog'] = max((rel(x, y) for x, y in zip(en, er)), default=0.0) if len(en) == len(er) else None
    r['distinct_new'] = len(set(new))
    r['distinct_ref'] = len(set(ref))
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--new', required=True)
    ap.add_argument('--ref', required=True)
    ap.add_argument('--q', type=int, required=True)
    ap.add_argument('--t', type=int, default=0)
    ap.add_argument('--ref_style', default='par2qo', choices=['par2qo', 'plain'])
    ap.add_argument('--keys')
    ap.add_argument('--skip_l', action='store_true', help='leave out the _l querylets')
    args = ap.parse_args()
    suffix = f'-q{args.q}-t{args.t}-50.txt'
    keys = args.keys.split(',') if args.keys else sorted(f[:-len(suffix)] for f in os.listdir(args.new) if f.endswith(suffix))
    bad = 0
    for k in keys:
        name = k.split('__')[0]
        if args.skip_l and (name.endswith('_l') or name.endswith('_l_2')):
            continue
        nf = f'{args.new}/{k}{suffix}'
        rf = f'{args.ref}/{name}{suffix}' if args.ref_style == 'par2qo' else f'{args.ref}/{name}.txt'
        if not os.path.exists(nf) or not os.path.exists(rf):
            print(f'{args.q}-{args.t} {k:22s} missing {"new" if not os.path.exists(nf) else "ref"}')
            bad += 1
            continue
        r = compare(load(nf), load(rf))
        fmt = lambda v: 'n/a' if v is None else f'{v:.3g}'
        verdict = 'EXACT' if r['exact'] else ('ACT-ONLY' if r['act_equal'] else 'DIFF')
        bad += verdict != 'EXACT'
        print(f"{args.q}-{args.t} {k:22s} {verdict:8s} n {r['n_new']}/{r['n_ref']} distinct {r['distinct_new']}/{r['distinct_ref']} "
              f"act_maxlog {fmt(r['act_maxlog'])} est_maxlog {fmt(r['est_maxlog'])}")
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
