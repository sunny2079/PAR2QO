"""Stage the PAR2QO train/test split for error-profile generation (RobDP).

Copies, byte for byte, the files of the released split into a new base path
(the released data/imdb-new is left untouched):
  <dst>/<q>-0_<w>/raw_data/<q>-0_50_training.txt   training conditions (trans input)
  <dst>/<q>-0_<w>/raw_data/<q>-0_training_50.json  the 50 training queries
  <dst>/<q>-0_<w>/raw_data/<q>-0_testing.json      the 200 test queries
  <dst>/<q>-0_<w>/raw_data/<q>-0_testing.txt
The split is the released one (param_gen_test_output.py, seed 2024: first 200
valid parameters = test, the rest = train, train_50 = train[:50]); nothing is
re-sampled.  Error profiles are built from the training queries only; the
test queries are copied for the later evaluation (testing_0 .. testing_199).

Usage (from code/): python3 ep_tools/stage_data.py --dst DIR [--workloads cardinality,kepler,csv] [--templates 1,2,...]
"""
import argparse
import json
import os
import shutil
import sys

WORKLOADS = ['cardinality', 'kepler', 'csv']


def stage(src, dst, q, w, n_train=50, n_test=200):
    """Copy one template/workload; returns an error string, or the number of
    training queries whose SQL also occurs in the test set."""
    t = f'{q}-0'
    s, d = f'{src}/{t}_{w}/raw_data', f'{dst}/{t}_{w}/raw_data'
    files = [f'{t}_{n_train}_training.txt', f'{t}_training_{n_train}.json', f'{t}_testing.json', f'{t}_testing.txt']
    if not all(os.path.exists(f'{s}/{f}') for f in files):
        return f'{t}_{w}: missing in {s}'
    train = json.load(open(f'{s}/{t}_training_{n_train}.json'))
    test = json.load(open(f'{s}/{t}_testing.json'))
    with open(f'{s}/{t}_{n_train}_training.txt') as f:
        n_lines = sum(1 for line in f if line.strip())
    if len(train) != n_train or n_lines != n_train:
        return f'{t}_{w}: {len(train)} training queries, {n_lines} training lines'
    if list(test) != [f'{t}_testing_{i}' for i in range(n_test)]:
        return f'{t}_{w}: test ids are not {t}_testing_0..{n_test - 1}'
    os.makedirs(d, exist_ok=True)
    for f in files:
        shutil.copyfile(f'{s}/{f}', f'{d}/{f}')
    # the released split shares some identical queries between train and test
    # (repeated parameter tuples); reported, not changed
    test_sql = set(map(_norm, test.values()))
    n_shared = sum(_norm(v) in test_sql for v in train.values())
    return n_shared


def _norm(sql):
    return ' '.join(sql.split())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', default='data/imdb-new')
    ap.add_argument('--dst', required=True)
    ap.add_argument('--workloads', default=','.join(WORKLOADS))
    ap.add_argument('--templates', default=','.join(str(q) for q in range(1, 34)))
    args = ap.parse_args()
    staged, skipped, shared = 0, [], {}
    for w in args.workloads.split(','):
        for q in map(int, args.templates.split(',')):
            r = stage(args.src, args.dst, q, w)
            if isinstance(r, str):
                skipped.append(r)
            else:
                staged += 1
                if r:
                    shared[f'{q}-0_{w}'] = r
    print(f'staged {staged} template/workload dirs into {args.dst}')
    for w in args.workloads.split(','):
        sw = {k: v for k, v in shared.items() if k.endswith('_' + w)}
        print(f'{w}: {len(sw)} templates have training queries that also occur in the test set'
              f' ({sum(sw.values())} of the training queries): {sw}')
    for s in skipped:
        print('SKIPPED:', s)
    return 0


if __name__ == '__main__':
    sys.exit(main())
