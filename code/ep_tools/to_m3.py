"""Convert PAR2QO error profiles of one template to RobDP m3's layout (RobDP).

m3 reads the profile of querylet <key> from <error_profile_path>/<key>.txt,
one "sel_true sel_est" point per line, both in [0, 1]; <key> is the SQL
alias of a base relation, or "a=b" (strcmp order) for the join of two base
relations (robustrows.c, make_querylet/pair_name).  The PAR2QO names
("mi_idx_it_r") do not say which aliases they mean when a template has
several (t1, t2, it2, miidx), so the aliases come from the reconstructed
params (cached_info/gen_real_error_params.json, element 6, written by
rebuild_meta.py from the template's SQL).

Writes <out>/<key>.txt and <out>/manifest.csv
  (m3_key, par2qo_name, kind, aliases, n_points, n_dropped, n_distinct_est, source).
kind: base | l | r | both | 3table.  "l"/"r" say which side carries the
template's predicates, "3table" profiles (x_y__z) are the x-y join with z's
predicate applied below it (gen_real_error_params_manual.json), stored under
the x=y key like the earlier renamed profiles.
Points outside [0, 1] (which m3 would skip with a WARNING) are dropped and
counted in n_dropped.

Usage (from code/): python3 ep_tools/to_m3.py --src DIR/error_profile --q 1 --out DIR [--params_file F]
"""
import argparse
import csv
import json
import os
import sys


def pair_name(a, b):
    return f'{a}={b}' if a <= b else f'{b}={a}'   # strcmp order for ASCII aliases


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', required=True, help='native error_profile dir of the template')
    ap.add_argument('--q', type=int, required=True)
    ap.add_argument('--t', type=int, default=0)
    ap.add_argument('--n', type=int, default=50)
    ap.add_argument('--out', required=True)
    ap.add_argument('--params_file', default='cached_info/gen_real_error_params.json')
    ap.add_argument('--name_fallback', action='store_true',
                    help='for a key x__y with no file, use x\'s file (the released runs wrote one file per name)')
    args = ap.parse_args()
    params = json.load(open(args.params_file))[f'{args.q}-{args.t}']
    os.makedirs(args.out, exist_ok=True)
    rows, seen, problems = [], {}, []
    for name, p in sorted(params.items()):
        src = f'{args.src}/{name}-q{args.q}-t{args.t}-{args.n}.txt'
        if not os.path.exists(src) and args.name_fallback and '__' in name and p[6]['kind'] != '3table':
            src = f'{args.src}/{name.split("__")[0]}-q{args.q}-t{args.t}-{args.n}.txt'
        if not os.path.exists(src):
            continue
        meta = p[6]
        al = meta['aliases']
        key = al[0] if meta['kind'] == 'base' else pair_name(al[0], al[1])
        if key in seen:
            problems.append(f'{name} and {seen[key]} both map to {key}')
            continue
        seen[key] = name
        pts, dropped = [], 0
        with open(src) as f:
            for line in f:
                if not line.strip():
                    continue
                a, e = map(float, line.split())
                if 0.0 <= a <= 1.0 and 0.0 <= e <= 1.0:
                    pts.append(line.strip())
                else:
                    dropped += 1
        with open(f'{args.out}/{key}.txt', 'w') as f:
            f.write('\n'.join(pts) + ('\n' if pts else ''))
        rows.append([key, name, meta['kind'], ' '.join(al) + (f" via {meta['via']}" if 'via' in meta else ''),
                     len(pts), dropped, len({x.split()[1] for x in pts}), os.path.basename(src)])
    with open(f'{args.out}/manifest.csv', 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['m3_key', 'par2qo_name', 'kind', 'aliases', 'n_points', 'n_dropped', 'n_distinct_est', 'source'])
        w.writerows(rows)
    print(f'{args.q}-{args.t}: {len(rows)} profiles -> {args.out}')
    for pr in problems:
        print('PROBLEM:', pr)
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
