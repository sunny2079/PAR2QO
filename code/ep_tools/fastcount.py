"""RobDP: the generator's (estimated, actual) row counts without running the joins.

The generator (gen_real_error_pqo.py) needs, for every querylet SQL, two
numbers: "Plan Rows" and "Actual Rows" of the first plan node below any
Aggregate/Gather/Sort/Materialize/Hash node, taken from EXPLAIN ANALYZE.  The
released code gets both by running every SQL in full, one at a time; a join
such as movie_info x movie_keyword then produces 158M rows only to be counted.

Counter returns the same two numbers faster and exactly:
  * est: plain EXPLAIN (no execution) of the same SQL, with the same SET
    commands (enable_material = off, max_parallel_workers_per_gather = 0), in
    a session that sets nothing else.  The planner runs the same way as under
    EXPLAIN ANALYZE, so "Plan Rows" is the same number.
  * act, single-table SQL "SELECT * FROM t AS a [WHERE w]": one scan of t per
    batch, count(*) FILTER (WHERE w) for every w of the batch.
  * act, two-table SQL whose WHERE is an AND of one equality a.x = b.y and
    predicates that each reference one of the two tables: per-key counts of
    each side (GROUP BY the join column, one scan per side and batch) and
    sum(left count * right count) over the keys both sides share.  That is
    the number of rows of the inner equi-join (NULL keys match nothing either
    way), without producing them.
  * anything else (three tables, a top-level OR, an unknown reference, a
    failed batch) runs as before: EXPLAIN ANALYZE through the fallback the
    generator passes in.
Every (est, act) is cached by SQL text for the life of the process, so the
left side of a "both" querylet and the full table of a single-table querylet
run once instead of once per condition pair.

Environment:
  PAR2QO_FASTCOUNT        1 (default) use this module; 0 = the released path
  PAR2QO_FASTCOUNT_CHECK  1 = also run the fallback for every batched SQL and
                          stop on any difference (for verification runs)
  PAR2QO_COUNT_WORK_MEM   work_mem of the counting queries only (default 1GB;
                          the est session keeps the server setting)
  PAR2QO_SQL_LOG          append every SQL asked for to this file
"""
import json
import os
import re
import subprocess
import sys

BASE_SETS = ["SET enable_material = off;", "SET max_parallel_workers_per_gather = 0;"]
SKIP_NODES = ('Aggregate', 'Gather', 'Sort', 'Materialize', 'Hash', 'Gather Merge')
MARK = '@@fastcount@@'
MAX_COLS = 200           # count columns per counting query
AGG_COLS = 8             # per-key count columns of the aggregated side per query


def plan_node(plan_json):
    """The node get_est_act_count() reads: below Aggregate/Gather/Sort/... ."""
    node = plan_json[0]['Plan']
    while node['Node Type'] in SKIP_NODES:
        node = node['Plans'][0]
    return node


# ---------------------------------------------------------------- SQL shape

def _split_top(s, word):
    """Split s at the top-level (depth 0, outside quotes) keyword `word`."""
    parts, depth, i, start, n = [], 0, 0, 0, len(s)
    wl = len(word)
    while i < n:
        ch = s[i]
        if ch == "'" or ch == '"':
            j = i + 1
            while j < n:
                if s[j] == ch:
                    if j + 1 < n and s[j + 1] == ch:   # '' or "" escape
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                return None                            # unterminated quote
            i = j + 1
            continue
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0 and s[i:i + wl].lower() == word \
                and (i == 0 or not (s[i - 1].isalnum() or s[i - 1] == '_')) \
                and (i + wl == n or not (s[i + wl].isalnum() or s[i + wl] == '_')):
            parts.append(s[start:i])
            i += wl
            start = i
            continue
        i += 1
    if depth != 0:
        return None
    parts.append(s[start:])
    return parts


_SELECT = re.compile(r'^\s*select\s+\*\s+from\s+', re.I)
_FROM_ITEM = re.compile(r'^\s*([A-Za-z_]\w*)(?:\s+(?:as\s+)?([A-Za-z_]\w*))?\s*$', re.I)
_EQ = re.compile(r'^\s*([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*$')
_REF = re.compile(r'(?<![\w.])([A-Za-z_]\w*)\s*\.\s*(?=[A-Za-z_"])')
_TRUE = re.compile(r'^[\s(]*(1\s*=\s*1|true)[\s)]*$', re.I)
_QUOTED = re.compile(r"'(?:[^']|'')*'")


def parse(sql):
    """('one', table, alias, where-or-None) | ('two', key, lpred, rpred) | None.

    key = (t1, a1, c1, t2, a2, c2) for the join a1.c1 = a2.c2 with (t1, a1)
    sorted before (t2, a2); lpred/rpred are the predicates of a1/a2 ('TRUE'
    when none)."""
    s = sql.strip()
    while s.endswith(';'):
        s = s[:-1].rstrip()
    m = _SELECT.match(s)
    if not m or ';' in s:
        return None
    parts = _split_top(s[m.end():], 'where')
    if parts is None or len(parts) > 2:
        return None
    where = parts[1].strip() if len(parts) == 2 else None
    tables = []
    for item in parts[0].split(','):
        fm = _FROM_ITEM.match(item)
        if not fm or fm.group(1).lower() in ('join', 'on', 'lateral'):
            return None
        tables.append((fm.group(1), fm.group(2) or fm.group(1)))
    aliases = [a for _, a in tables]
    if len(set(aliases)) != len(aliases):
        return None
    if len(tables) == 1:
        return ('one', tables[0][0], tables[0][1], where or None)
    if len(tables) != 2 or not where:
        return None
    conj = _split_top(where, 'and')
    if conj is None:
        return None
    eq, side = None, {aliases[0]: [], aliases[1]: []}
    for c in conj:
        c = c.strip()
        if not c:
            return None
        ors = _split_top(c, 'or')
        if ors is None or len(ors) > 1:
            return None                 # "A OR B AND j" is A OR (B AND j)
        em = _EQ.match(c)
        if em and em.group(1) in side and em.group(3) in side and em.group(1) != em.group(3):
            if eq is not None:
                return None
            eq = em.groups()
            continue
        refs = set(_REF.findall(_QUOTED.sub("''", c)))
        if not refs:
            if _TRUE.match(c):
                continue
            return None
        if len(refs) != 1 or not refs <= set(side):
            return None
        side[refs.pop()].append(c)
    if eq is None:
        return None
    tab = dict((a, t) for t, a in tables)
    a1, c1, a2, c2 = eq
    l = (tab[a1], a1, c1)
    r = (tab[a2], a2, c2)
    if (l[0], l[1]) > (r[0], r[1]):
        l, r = r, l
    pred = lambda a: ' AND '.join(f'({c})' for c in side[a]) or 'TRUE'
    return ('two', l + r, pred(l[1]), pred(r[1]))


# ---------------------------------------------------------------- psql

class _Psql:
    def __init__(self, conninfo, psql):
        self.ci, self.psql = conninfo, psql

    def run(self, script):
        out = subprocess.run([self.psql, '-X', '-q', '-At', '-v', 'ON_ERROR_STOP=1',
                              '-h', self.ci['host'], '-p', str(self.ci['port']),
                              '-U', self.ci['user'], '-d', self.ci['dbname']],
                             input=script, capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f'psql failed: {out.stderr.strip()[:2000]}')
        return out.stdout


class Counter:
    def __init__(self, conninfo, psql, fallback, check=False, work_mem='1GB', sql_log=None):
        self.db = _Psql(conninfo, psql)
        self.fallback = fallback        # sql -> (est, act), the released path
        self.check = check
        self.work_mem = work_mem
        self.sql_log = sql_log
        self.est, self.act = {}, {}
        self.stats = dict(explain=0, batched=0, fallback=0, count_queries=0)

    # -- public
    def get(self, sql):
        if self.sql_log:
            with open(self.sql_log, 'a') as f:
                f.write(json.dumps(sql) + '\n')
        if sql not in self.act:
            self.prefetch([sql])
        return self.est[sql], self.act[sql]

    def prefetch(self, sqls):
        todo = [q for q in dict.fromkeys(sqls) if q not in self.act]
        if not todo:
            return
        ones, twos, rest = {}, {}, []
        for q in todo:
            p = parse(q)
            if p is None:
                rest.append(q)
            elif p[0] == 'one':
                ones.setdefault((p[1], p[2]), {}).setdefault(p[3] or 'TRUE', []).append(q)
            else:
                twos.setdefault(p[1], {}).setdefault((p[2], p[3]), []).append(q)
        for key, preds in ones.items():
            if not self._count_one(key, preds):
                rest += [q for qs in preds.values() for q in qs]
        for key, pairs in twos.items():
            if not self._count_two(key, pairs):
                rest += [q for qs in pairs.values() for q in qs]
        batched = [q for q in todo if q in self.act]
        self._explain(batched)
        self.stats['batched'] += len(batched)
        for q in rest:
            self.est[q], self.act[q] = self.fallback(q)
            self.stats['fallback'] += 1
        if self.check:
            for q in batched:
                ref = tuple(self.fallback(q))
                if ref != (self.est[q], self.act[q]):
                    raise AssertionError(f'fastcount {(self.est[q], self.act[q])} != released {ref}\n{q}')

    # -- counting
    def _count_script(self, sql):
        return '\n'.join(BASE_SETS + [f"SET work_mem = '{self.work_mem}';", sql + ';'])

    def _run_counts(self, sql, n):
        self.stats['count_queries'] += 1
        try:
            line = self.db.run(self._count_script(sql)).strip().splitlines()[-1]
        except RuntimeError as e:
            print(f'fastcount: counting query failed, falling back: {e}', file=sys.stderr)
            return None
        vals = line.split('|')
        if len(vals) != n:
            return None
        return [int(v) if v != '' else 0 for v in vals]

    def _count_one(self, key, preds):
        table, alias = key
        ws = list(preds)
        for i in range(0, len(ws), MAX_COLS):
            chunk = ws[i:i + MAX_COLS]
            cols = ', '.join(f'count(*) FILTER (WHERE {w})' for w in chunk)
            vals = self._run_counts(f'SELECT {cols} FROM {table} AS {alias}', len(chunk))
            if vals is None:
                return False
            for w, v in zip(chunk, vals):
                for q in preds[w]:
                    self.act[q] = v
        return True

    def _count_two(self, key, pairs):
        """Rows of t1 a1 JOIN t2 a2 ON a1.c1 = a2.c2 for every (lpred, rpred).

        One side (the one with fewer distinct predicates) is counted per join
        key, one column per predicate, at most AGG_COLS columns per query; the
        other side is scanned row by row against it: for a pair (p, q) the
        join has sum over the scanned side's rows satisfying p of the
        aggregated count of q at that row's key.  Rows that satisfy none of a
        query's predicates are filtered out first.  The scanned side is never
        grouped, so memory stays at (keys x AGG_COLS) counts."""
        t1, a1, c1, t2, a2, c2 = key
        lps = list(dict.fromkeys(lp for lp, _ in pairs))
        rps = list(dict.fromkeys(rp for _, rp in pairs))
        if len(lps) < len(rps):        # aggregate the side with fewer predicates
            agg, scan, flip = (t1, a1, c1, lps), (t2, a2, c2), True
        else:
            agg, scan, flip = (t2, a2, c2, rps), (t1, a1, c1), False
        ta, aa, ca, aps = agg
        ts, as_, cs = scan
        for i in range(0, len(aps), AGG_COLS):
            achunk = aps[i:i + AGG_COLS]
            aidx = {p: j for j, p in enumerate(achunk)}
            # (scan predicate, agg predicate) -> the pair key of `pairs`
            want = {}
            for lp, rp in pairs:
                sp, ap = (rp, lp) if flip else (lp, rp)
                if ap in aidx:
                    want[(sp, ap)] = (lp, rp)
            plist = list(want)
            acols = ', '.join(f'count(*) FILTER (WHERE {p}) AS y{j}' for j, p in enumerate(achunk))
            awhere = ' OR '.join(f'({p})' for p in achunk)
            for k in range(0, len(plist), MAX_COLS):
                chunk = plist[k:k + MAX_COLS]
                sums = ', '.join(f'sum(a.y{aidx[ap]}) FILTER (WHERE {sp})' for sp, ap in chunk)
                swhere = ' OR '.join(f'({p})' for p in dict.fromkeys(sp for sp, _ in chunk))
                sql = (f'WITH a AS MATERIALIZED (SELECT {aa}.{ca} AS k, {acols} FROM {ta} AS {aa} '
                       f'WHERE {awhere} GROUP BY 1) '
                       f'SELECT {sums} FROM {ts} AS {as_} JOIN a ON {as_}.{cs} = a.k WHERE {swhere}')
                vals = self._run_counts(sql, len(chunk))
                if vals is None:
                    return False
                for pr, v in zip(chunk, vals):
                    for q in pairs[want[pr]]:
                        self.act[q] = v
        return True

    # -- estimates
    def _explain(self, sqls):
        sqls = [q for q in sqls if q not in self.est]
        for i in range(0, len(sqls), 200):
            chunk = sqls[i:i + 200]
            script = list(BASE_SETS)
            for q in chunk:
                script += ['EXPLAIN (FORMAT JSON) ' + q.strip().rstrip(';') + ';', f'\\echo {MARK}']
            out = self.db.run('\n'.join(script))
            plans = out.split(MARK + '\n')
            if len(plans) != len(chunk) + 1:
                raise RuntimeError(f'fastcount: expected {len(chunk)} plans, got {len(plans) - 1}')
            for q, text in zip(chunk, plans):
                self.est[q] = plan_node(json.loads(text))['Plan Rows']
            self.stats['explain'] += len(chunk)


def from_env(conninfo, fallback):
    if os.environ.get('PAR2QO_FASTCOUNT', '1').lower() in ('0', 'off', 'false'):
        return None
    return Counter(conninfo, os.environ.get('PAR2QO_PSQL', 'psql'), fallback,
                   check=os.environ.get('PAR2QO_FASTCOUNT_CHECK', '0') == '1',
                   work_mem=os.environ.get('PAR2QO_COUNT_WORK_MEM', '1GB'),
                   sql_log=os.environ.get('PAR2QO_SQL_LOG') or None)
