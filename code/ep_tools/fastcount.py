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

Resuming inside a querylet: with PAR2QO_CACHE set, every number is also
appended to that file (one JSON line per SQL as soon as its counting query,
EXPLAIN batch or fallback finishes) and read back when the process starts,
so a querylet that was stopped (Ctrl-C, timeout, crash) skips the counting
queries that already finished.  The first line holds the statistics
fingerprint (PAR2QO_STATS_MD5); a file written under other statistics is
set aside, not read.  The numbers are the same either way, so the profile is
the same file.

Progress: with PAR2QO_PROGRESS set, "<stage> <done> <total>" is written to
that file while the batch runs (one unit = one counting query, EXPLAIN batch
or fallback SQL), for run_error_profile.sh's per-querylet bar.

Environment:
  PAR2QO_FASTCOUNT        1 (default) use this module; 0 = the released path
  PAR2QO_FASTCOUNT_CHECK  1 = also run the fallback for every batched SQL and
                          stop on any difference (for verification runs)
  PAR2QO_COUNT_WORK_MEM   work_mem of the counting queries only (default 1GB;
                          the est session keeps the server setting)
  PAR2QO_SQL_LOG          append every SQL asked for to this file
  PAR2QO_CACHE            per-querylet result file to resume from (above)
  PAR2QO_STATS_MD5        statistics fingerprint the cache file must match
  PAR2QO_PROGRESS         progress file (above)
"""
import json
import os
import re
import subprocess
import sys
import time

BASE_SETS = ["SET enable_material = off;", "SET max_parallel_workers_per_gather = 0;"]
SKIP_NODES = ('Aggregate', 'Gather', 'Sort', 'Materialize', 'Hash', 'Gather Merge')
MARK = '@@fastcount@@'
MAX_COLS = 200           # count columns per counting query
AGG_COLS = 8             # per-key count columns of the aggregated side per query
EXPLAIN_BATCH = 200      # EXPLAINs per psql call


class Progress:
    """'<stage> <done> <total>' in a file, rewritten at most twice a second."""

    def __init__(self, path):
        self.path, self.last = path, 0.0

    def __call__(self, stage, done, total, force=False):
        if not self.path:
            return
        now = time.monotonic()
        if not force and done < total and now - self.last < 0.5:
            return
        self.last = now
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as f:
            f.write(f'{stage} {done} {total}\n')
        os.replace(tmp, self.path)


class ResultCache:
    """The (est, act) of every SQL a querylet asked for, on disk, to resume."""

    def __init__(self, path, stats):
        self.path, self.stats, self.f = path, stats or '', None
        self.loaded = 0

    def load(self, est, act):
        if not self.path or not os.path.exists(self.path):
            return
        with open(self.path) as f:
            lines = f.read().split('\n')
        try:
            head = json.loads(lines[0])
        except (ValueError, IndexError):
            head = {}
        if head.get('stats') != self.stats:
            os.replace(self.path, self.path + '.stale')
            print(f'fastcount: {self.path} was written under other statistics; set aside', file=sys.stderr)
            return
        for line in lines[1:]:
            try:
                r = json.loads(line)
            except ValueError:
                continue                     # the last line of a killed run
            if 'est' in r:
                est[r['q']] = r['est']
            if 'act' in r:
                act[r['q']] = r['act']
            self.loaded += 1

    def put(self, sql, **vals):
        if not self.path:
            return
        if self.f is None:
            new = not os.path.exists(self.path)
            self.f = open(self.path, 'a')
            if new:
                self.f.write(json.dumps({'stats': self.stats}) + '\n')
        self.f.write(json.dumps(dict(q=sql, **vals)) + '\n')
        self.f.flush()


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
    def __init__(self, conninfo, psql, fallback, check=False, work_mem='1GB', sql_log=None,
                 cache=None, stats_md5=None, progress=None):
        self.db = _Psql(conninfo, psql)
        self.fallback = fallback        # sql -> (est, act), the released path
        self.check = check
        self.work_mem = work_mem
        self.sql_log = sql_log
        self.est, self.act = {}, {}
        self.cache = ResultCache(cache, stats_md5)
        self.cache.load(self.est, self.act)
        self.progress = Progress(progress)
        self.stats = dict(explain=0, batched=0, fallback=0, count_queries=0,
                          from_cache=self.cache.loaded)

    # -- public
    def get(self, sql):
        if self.sql_log:
            with open(self.sql_log, 'a') as f:
                f.write(json.dumps(sql) + '\n')
        if sql not in self.act:
            self.prefetch([sql])
        return self.est[sql], self.act[sql]

    def prefetch(self, sqls):
        """Count and estimate every SQL of sqls not known yet.

        Plans the whole batch first (counting queries, EXPLAIN batches,
        fallbacks), so the progress file knows the total, then runs it."""
        todo = [q for q in dict.fromkeys(sqls) if q not in self.act or q not in self.est]
        if not todo:
            return
        ones, twos, rest, parsed = {}, {}, [], []
        for q in todo:
            p = parse(q)
            if p is None:
                rest.append(q)
                continue
            parsed.append(q)
            if q in self.act:
                continue                        # counted by an earlier run, EXPLAIN only
            if p[0] == 'one':
                ones.setdefault((p[1], p[2]), {}).setdefault(p[3] or 'TRUE', []).append(q)
            else:
                twos.setdefault(p[1], {}).setdefault((p[2], p[3]), []).append(q)
        groups = [self._jobs_one(k, v) for k, v in ones.items()] + \
                 [self._jobs_two(k, v) for k, v in twos.items()]
        need_est = [q for q in parsed if q not in self.est]
        n_explain = -(-len(need_est) // EXPLAIN_BATCH)
        total = n_explain + sum(len(jobs) for _, jobs in groups) + len(rest)
        done = 0
        self.progress('count', done, total, force=True)
        for i in range(0, len(need_est), EXPLAIN_BATCH):
            self._explain(need_est[i:i + EXPLAIN_BATCH])
            done += 1
            self.progress('count', done, total)
        for members, jobs in groups:
            for j, (sql, targets) in enumerate(jobs):
                vals = self._run_counts(sql, len(targets))
                if vals is None:                # this group runs the released way
                    total -= len(jobs) - j
                    fb = [q for q in members if q not in rest]
                    rest += fb
                    total += len(fb)
                    break
                for qs, v in zip(targets, vals):
                    for q in qs:
                        self.act[q] = v
                        self.cache.put(q, act=v)
                done += 1
                self.progress('count', done, total)
        batched = [q for q in parsed if q not in rest]
        self.stats['batched'] += len(batched)
        for q in rest:
            self.est[q], self.act[q] = self.fallback(q)
            self.cache.put(q, est=self.est[q], act=self.act[q])
            self.stats['fallback'] += 1
            done += 1
            self.progress('count', done, total)
        self.progress('count', done, total, force=True)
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

    def _jobs_one(self, key, preds):
        """(members, [(counting sql, [SQLs per result column])])"""
        table, alias = key
        ws = list(preds)
        jobs = []
        for i in range(0, len(ws), MAX_COLS):
            chunk = ws[i:i + MAX_COLS]
            cols = ', '.join(f'count(*) FILTER (WHERE {w})' for w in chunk)
            jobs.append((f'SELECT {cols} FROM {table} AS {alias}', [preds[w] for w in chunk]))
        return [q for qs in preds.values() for q in qs], jobs

    def _jobs_two(self, key, pairs):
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
        jobs = []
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
                jobs.append((sql, [pairs[want[pr]] for pr in chunk]))
        return [q for qs in pairs.values() for q in qs], jobs

    # -- estimates
    def _explain(self, sqls):
        sqls = [q for q in sqls if q not in self.est]
        for i in range(0, len(sqls), EXPLAIN_BATCH):
            chunk = sqls[i:i + EXPLAIN_BATCH]
            script = list(BASE_SETS)
            for q in chunk:
                script += ['EXPLAIN (FORMAT JSON) ' + q.strip().rstrip(';') + ';', f'\\echo {MARK}']
            out = self.db.run('\n'.join(script))
            plans = out.split(MARK + '\n')
            if len(plans) != len(chunk) + 1:
                raise RuntimeError(f'fastcount: expected {len(chunk)} plans, got {len(plans) - 1}')
            for q, text in zip(chunk, plans):
                self.est[q] = plan_node(json.loads(text))['Plan Rows']
                self.cache.put(q, est=self.est[q])
            self.stats['explain'] += len(chunk)


def from_env(conninfo, fallback):
    if os.environ.get('PAR2QO_FASTCOUNT', '1').lower() in ('0', 'off', 'false'):
        return None
    return Counter(conninfo, os.environ.get('PAR2QO_PSQL', 'psql'), fallback,
                   check=os.environ.get('PAR2QO_FASTCOUNT_CHECK', '0') == '1',
                   work_mem=os.environ.get('PAR2QO_COUNT_WORK_MEM', '1GB'),
                   sql_log=os.environ.get('PAR2QO_SQL_LOG') or None,
                   cache=os.environ.get('PAR2QO_CACHE') or None,
                   stats_md5=os.environ.get('PAR2QO_STATS_MD5') or None,
                   progress=os.environ.get('PAR2QO_PROGRESS') or None)
