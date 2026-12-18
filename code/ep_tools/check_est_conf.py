"""RobDP: does a server configuration change the generator's estimates?

Reads the SQL a generator run asked for (PAR2QO_SQL_LOG, one JSON string per
line), plans each one with plain EXPLAIN twice -- once with the generator's
own SET commands, once with those plus --set GUCs (e.g. the paper conf's
planner settings) -- and compares "Plan Rows" of the node the generator reads.
Nothing is executed.

  python3 ep_tools/check_est_conf.py --sql_log LOG \
      --set enable_bitmapscan=off --set enable_memoize=off --set work_mem=4GB ...

Connection: PAR2QO_PGHOST/PGPORT/PGUSER/DB, PAR2QO_PSQL, as for the generator.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ep_tools.fastcount import BASE_SETS, MARK, _Psql, plan_node  # noqa: E402


def conninfo():
    return dict(host=os.environ.get('PAR2QO_PGHOST', '/tmp'),
                port=os.environ.get('PAR2QO_PGPORT', '5432'),
                user=os.environ.get('PAR2QO_PGUSER', os.environ.get('USER', 'postgres')),
                dbname=os.environ.get('PAR2QO_DB', 'imdb'))


def plan_rows(db, sets, sqls):
    rows = []
    for i in range(0, len(sqls), 200):
        chunk = sqls[i:i + 200]
        script = list(sets)
        for q in chunk:
            script += ['EXPLAIN (FORMAT JSON) ' + q.strip().rstrip(';') + ';', f'\\echo {MARK}']
        plans = db.run('\n'.join(script)).split(MARK + '\n')[:-1]
        assert len(plans) == len(chunk)
        for text in plans:
            node = plan_node(json.loads(text))
            rows.append((node['Plan Rows'], node['Node Type']))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--sql_log', required=True)
    ap.add_argument('--set', action='append', default=[], help='name=value, repeatable')
    a = ap.parse_args()
    sqls = list(dict.fromkeys(json.loads(l) for l in open(a.sql_log) if l.strip()))
    extra = []
    for kv in a.set:
        k, v = kv.split('=', 1)
        extra.append(f"SET {k} = '{v}';")
    db = _Psql(conninfo(), os.environ.get('PAR2QO_PSQL', 'psql'))
    base = plan_rows(db, BASE_SETS, sqls)
    conf = plan_rows(db, BASE_SETS + extra, sqls)
    diff = [(q, b, c) for q, b, c in zip(sqls, base, conf) if b[0] != c[0]]
    node_changed = sum(b[1] != c[1] for b, c in zip(base, conf))
    print(f'{len(sqls)} SQL, Plan Rows differ in {len(diff)}, read node type differs in {node_changed}')
    for q, b, c in diff[:20]:
        print(f'  {b} -> {c}: {" ".join(q.split())[:200]}')
    sys.exit(1 if diff else 0)


if __name__ == '__main__':
    main()
