"""Which querylets of a template can run on the connected database (RobDP).

A querylet runs the SQL of its querylet template and of its left/right (or
full-table) templates, see gen_real_error_pqo.gen_real_error.  It is runnable
when every table those statements read exists.  Prints the runnable querylet
keys comma-separated (the --only argument of gen_real_error_pqo.py) and, on
stderr, the skipped ones with the missing tables.

Usage (from code/): python3 ep_tools/runnable.py --q 1 [--params_file F] [--tables_file F]
                         [--check SAMPLE_CSV] [--fix_l]
  --tables_file: one table name per line (default: ask the database via psql,
  connection from PAR2QO_PGHOST/PORT/USER/DB and PAR2QO_PSQL).
  --check: also EXPLAIN (no ANALYZE) every statement of every runnable
  querylet with the first conditions of each side from SAMPLE_CSV, built as
  gen_real_error builds them; a querylet whose SQL fails is skipped.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from querylets import querylet  # noqa: E402


def db_tables():
    psql = os.environ.get('PAR2QO_PSQL', 'psql')
    out = subprocess.run([psql, '-X', '-At', '-h', os.environ.get('PAR2QO_PGHOST', '/tmp'),
                          '-p', os.environ.get('PAR2QO_PGPORT', '5432'),
                          '-U', os.environ.get('PAR2QO_PGUSER', os.environ.get('USER', 'postgres')),
                          '-d', os.environ.get('PAR2QO_DB', 'imdbloadbase'),
                          '-c', "SELECT relname FROM pg_class WHERE relkind IN ('r','p','v','m') "
                                "AND relnamespace = 'public'::regnamespace"],
                         capture_output=True, text=True, check=True)
    return set(out.stdout.split())


def sql_tables(sql):
    m = re.search(r'\bfrom\b(.*?)(\bwhere\b|;|$)', sql, re.S | re.I)
    if not m:
        return set()
    return {t for t, _ in re.findall(r'(\w+)\s+AS\s+(\w+)', m.group(1), re.I)}


def qlet_statements(p, lc='1=1', rc='1=1', fix_l=False):
    """The statements gen_real_error runs for left/right conditions lc, rc."""
    left, lq, right, rq, qname, single = p[:6]
    if fix_l and not single and right == 'x' and left != 'x':
        out = [querylet('imdb', rc, lc, qname)]
    else:
        out = [querylet('imdb', lc, rc, qname)]
    if single:
        out.append(querylet('imdb', lc, rc, qname.replace('1', '').replace('2', '') + '_full'))
    else:
        out += [querylet('imdb', rc, lc, 'template_' + lq), querylet('imdb', lc, rc, 'template_' + rq)]
    return out


def first_conditions(sample_csv, q):
    """The first condition of each table, as gen_real_error builds condition_dict."""
    import csv
    conds = {'x': '1=1', 'mk': '1=1', 'akat': '1=1', 'cc': '1=1'}
    with open(sample_csv, encoding='ISO-8859-1') as f:
        for r in csv.DictReader(f):
            if r['Condition'] != '1=1' and r['Table'] not in conds:
                conds[r['Table']] = r['Condition']
    if q in (11, 21, 27):
        conds['mc'] = 'mc.note IS NULL'
    return conds


def explain_ok(sql):
    psql = os.environ.get('PAR2QO_PSQL', 'psql')
    out = subprocess.run([psql, '-X', '-q', '-At', '-v', 'ON_ERROR_STOP=1', '-h', os.environ.get('PAR2QO_PGHOST', '/tmp'),
                          '-p', os.environ.get('PAR2QO_PGPORT', '5432'),
                          '-U', os.environ.get('PAR2QO_PGUSER', os.environ.get('USER', 'postgres')),
                          '-d', os.environ.get('PAR2QO_DB', 'imdbloadbase'), '-c', 'EXPLAIN ' + sql],
                         capture_output=True, text=True)
    return out.returncode == 0, out.stderr.strip().splitlines()[0] if out.stderr.strip() else ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--q', type=int, required=True)
    ap.add_argument('--t', type=int, default=0)
    ap.add_argument('--params_file', default='cached_info/gen_real_error_params.json')
    ap.add_argument('--tables_file')
    ap.add_argument('--check')
    ap.add_argument('--fix_l', action='store_true')
    args = ap.parse_args()
    conds = first_conditions(args.check, args.q) if args.check else None
    have = set(open(args.tables_file).read().split()) if args.tables_file else db_tables()
    params = json.load(open(args.params_file)).get(f'{args.q}-{args.t}', {})
    ok = []
    for key, p in params.items():
        need = set()
        for sql in qlet_statements(p):
            need |= sql_tables(sql)
        missing = sorted(need - have)
        if missing:
            print(f'skip {args.q}-{args.t} {key}: missing {",".join(missing)}', file=sys.stderr)
            continue
        if conds is not None:
            if p[0] not in conds or p[2] not in conds:
                print(f'skip {args.q}-{args.t} {key}: no condition for {p[0]}/{p[2]} in {args.check}', file=sys.stderr)
                continue
            errs = [e for good, e in map(explain_ok, qlet_statements(p, conds[p[0]], conds[p[2]], args.fix_l)) if not good]
            if errs:
                print(f'skip {args.q}-{args.t} {key}: SQL fails: {errs[0]}', file=sys.stderr)
                continue
        ok.append(key)
    print(','.join(ok))


if __name__ == '__main__':
    main()
