"""Rebuild the two metadata files the released PAR2QO repo lacks (RobDP).

1. cached_info/query_to_local_selection_dict.json: for each template, the
   table name (as used in sample-*.csv) of every column of the training txt.
   trans_pqo_combination_to_csv.py writes sample.csv column by column, so the
   map is read off the existing data/imdb-new/<t>_<w>/sample-50.csv files and
   checked against the training txt (value and frequency of every row).

2. cached_info/gen_real_error_params.json: for each template, one entry per
   querylet, in the format gen_real_error_pqo.py unpacks
   (left, left_qlet, right, right_qlet, querylet_template, single_table).
   The released repo only has the params of the robustness runs; the base
   runs' params came from parse_query() on a patched PostgreSQL's debug logs.
   They are rebuilt from the profile files the released runs produced (the
   file sets agree across the three workloads and the RobDP backup), with
   parse_query()'s rules.  Keys are output file names; a single-table "it"
   gets one entry per info_type role ("it__it_mi", "it__it_miidx"), since the
   released runs wrote both roles to the same it.txt.

Usage (from code/): python3 ep_tools/rebuild_meta.py [--data data/imdb-new]
"""
import argparse
import csv
import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from querylets import querylet  # noqa: E402
from jobsql import JobQuery, std  # noqa: E402

WORKLOADS = ['cardinality', 'kepler', 'csv']
TOKENS = ['aka_t', 'mi_idx', 'cct1', 'cct2', 'cct', 'chn', 'an', 'cc', 'ci', 'cn', 'ct', 'it',
          'k', 'kt', 'lt', 'mc', 'mi', 'mk', 'ml', 'n', 'pi', 'rt', 't']
IT_ROLE = {'mi': 'it_mi', 'mi_idx': 'it_miidx', 'pi': 'it_pi'}


def read_training_txt(path, num):
    """The same parser as trans_pqo_combination_to_csv.main()."""
    def remove_last_comma(string):
        index = string.rfind(',')
        if index != -1:
            return string[:index] + string[index + 1:]
        return string
    data = []
    with open(path, 'r') as file:
        for i in range(num):
            line = file.readline().strip()
            if i == num - 1:
                line += ','
            line = remove_last_comma(line)
            line = line.strip('[]')
            result = []
            for e in line.split('", "'):
                e = e.strip()
                if e.startswith('"'):
                    e = e[1:]
                if e.endswith('"'):
                    e = e[:-1]
                result.append(e)
            data.append(result)
    return data


def column_tables(train_txt, sample_csv, num=50):
    """Table of each training column, read off sample.csv (written column by column)."""
    data = read_training_txt(train_txt, num)
    ncol = len(data[0])
    counters = [collections.Counter(row[i] for row in data) for i in range(ncol)]
    with open(sample_csv, encoding='ISO-8859-1') as f:
        rows = list(csv.DictReader(f))
    tables, pos = [], 0
    for c in counters:
        block = rows[pos:pos + len(c)]
        if len(block) != len(c) or len({r['Table'] for r in block}) != 1:
            raise ValueError(f'{sample_csv}: column {len(tables)} does not line up')
        tab = block[0]['Table']
        for (value, freq), r in zip(c.items(), block):
            if 'cct' in value:  # the special case of trans_pqo_combination_to_csv
                value = value.replace('cct', tab)
            # sample.csv is read back as ISO-8859-1; compare the UTF-8 bytes
            if value.encode('utf-8').decode('ISO-8859-1') != r['Condition'] or int(r['Frequency']) != freq:
                raise ValueError(f'{sample_csv}: row {pos} mismatch: {value!r} {freq} vs {r}')
        tables.append(tab)
        pos += len(c)
    if pos != len(rows):
        raise ValueError(f'{sample_csv}: {len(rows) - pos} rows left over')
    return tables


def split_pair(rest):
    for a in TOKENS:
        if rest.startswith(a + '_') and rest[len(a) + 1:] in TOKENS:
            return a, rest[len(a) + 1:]
    raise ValueError(f'cannot split {rest!r}')


def canon(alias):
    """The querylets.py table token of a SQL alias (template 13 writes miidx)."""
    s = std(alias)
    return 'mi_idx' if s == 'miidx' else s


def _matches(alias, token):
    # a file-name token names an alias ("cct1") or a standard alias ("t" for t1, t2)
    return alias == token or (canon(alias) == token and token not in ('cct1', 'cct2'))


def params_for(name, jq, csv_tables, manual, q):
    """[(out_name, params)] for one released profile file name.  params[6] is
    a dict with the SQL aliases of the querylet (used by to_m3.py)."""
    def csvname(alias, partner):
        if alias in csv_tables:
            return alias
        if std(alias) == 'it' and partner is not None and IT_ROLE.get(canon(partner)) in csv_tables:
            return IT_ROLE[canon(partner)]
        if std(alias) in csv_tables:
            return std(alias)
        if q in (11, 21, 27) and std(alias) == 'mc':   # condition fixed in gen_real_error
            return 'mc'
        raise ValueError(f'no sample.csv table for alias {alias}')

    def it_partner(alias):
        ps = [b for b in jq.aliases if b != alias and jq.joined(alias, b) and canon(b) in IT_ROLE]
        return ps[0] if len(ps) == 1 else None

    if name in TOKENS:
        cands = [a for a in jq.aliases if _matches(a, name) and jq.restricted(a)]
        if not cands:
            raise ValueError(f'no restricted alias for {name}')
        qname = 'template_' + name if querylet('imdb', '1=1', '1=1', 'template_' + name) else 'template_' + std(name)
        out = []
        for a in sorted(cands):
            c = csvname(a, it_partner(a) if std(a) == 'it' else None)
            on = name if len(cands) == 1 else f'{name}__{c}'
            out.append((on, ['x', '', c, '', qname, True, {'kind': 'base', 'aliases': [a]}]))
        return out
    if '__' in name:
        x, rest = name.split('_', 1) if name.startswith(('mk_', 'mc_', 'n_', 't_')) else (None, None)
        for key, p in manual.items():
            if p[4] == 'template_' + name:
                a_tok, b_tok = name.split('__')[0].split('_', 1)
                cands = [(a, b) for a in jq.aliases for b in jq.aliases
                         if a != b and _matches(a, a_tok) and _matches(b, b_tok) and jq.joined(a, b)]
                if len(cands) != 1:
                    raise ValueError(f'{len(cands)} alias pairs for {name}')
                return [(name, list(p) + [{'kind': '3table', 'aliases': list(cands[0]),
                                           'via': name.split('__')[1]}])]
        raise ValueError(f'no manual params for {name}')
    m = re.match(r'(.*)_(both|l_2|l|r)$', name)
    if not m:
        raise ValueError(f'cannot parse {name}')
    A, B = split_pair(m.group(1))
    kind = m.group(2)[0] if m.group(2) != 'both' else 'both'
    want = {'both': (True, True), 'l': (True, False), 'r': (False, True)}[kind]
    cands = [(a, b) for a in jq.aliases for b in jq.aliases
             if a != b and _matches(a, A) and _matches(b, B) and jq.joined(a, b)
             and (jq.restricted(a), jq.restricted(b)) == want]
    if not cands:
        raise ValueError(f'no joined alias pair with pattern {kind} for {name}')
    out = []
    for a, b in sorted(cands):
        if kind == 'both':
            p = [csvname(a, b), A, csvname(b, a), B]
        elif kind == 'l':
            p = [csvname(a, b), A, 'x', B + '_full']
        else:
            p = ['x', A + '_full', csvname(b, a), B]
        on = name if len(cands) == 1 else f'{name}__{a}_{b}'
        out.append((on, p + ['template_' + name, False, {'kind': kind, 'aliases': [a, b]}]))
    return out


def check_params(p, csv_tables, q):
    left, lq, right, rq, qname, single = p[:6]
    assert querylet('imdb', '1=1', '1=1', qname) is not None, qname
    if single:   # gen_real_error's rule for the full-table querylet
        assert querylet('imdb', '1=1', '1=1', qname.replace('1', '').replace('2', '') + '_full') is not None, qname
    else:
        assert querylet('imdb', '1=1', '1=1', 'template_' + lq) is not None, lq
        assert querylet('imdb', '1=1', '1=1', 'template_' + rq) is not None, rq
    for side in (left, right):
        assert side in ('x', 'mk', 'akat', 'cc') or side in csv_tables or (side == 'mc' and q in (11, 21, 27)), \
            f'{side} not in sample.csv'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', default='data/imdb-new')
    ap.add_argument('--out_dir', default='cached_info')
    args = ap.parse_args()
    manual = json.load(open('cached_info/gen_real_error_params_manual.json'))

    sel_dict, params, problems = {}, {}, []
    for q in range(1, 34):
        t = f'{q}-0'
        # 1. column -> table, checked on every workload that has the files
        maps = {}
        for w in WORKLOADS:
            d = f'{args.data}/{t}_{w}'
            txt, scsv = f'{d}/raw_data/{t}_50_training.txt', f'{d}/sample-50.csv'
            if os.path.exists(txt) and os.path.exists(scsv):
                try:
                    maps[w] = column_tables(txt, scsv)
                except ValueError as e:
                    problems.append(str(e))
        if not maps:
            problems.append(f'{t}: no training data')
            continue
        if len({tuple(v) for v in maps.values()}) != 1:
            problems.append(f'{t}: column map differs across workloads: {maps}')
        sel_dict[t] = next(iter(maps.values()))
        csv_tables = set(sel_dict[t])

        # 2. querylet params from the released profile file names
        names = set()
        for w in WORKLOADS:
            d = f'{args.data}/{t}_{w}/error_profile'
            if os.path.isdir(d):
                names |= {re.sub(rf'-q{q}-t0-50\.txt$', '', f) for f in os.listdir(d)
                          if f.endswith(f'-q{q}-t0-50.txt')}
        names.discard('test')
        w0 = next(iter(maps))
        jq = JobQuery(next(iter(json.load(open(f'{args.data}/{t}_{w0}/raw_data/{t}_training_50.json')).values())))
        entry = {}
        for name in sorted(names):
            try:
                for out, p in params_for(name, jq, csv_tables, manual.get(t, {}), q):
                    check_params(p, csv_tables, q)
                    entry[out] = p
            except (ValueError, AssertionError) as e:
                problems.append(f'{t} {name}: {e}')
        params[t] = entry

    os.makedirs(args.out_dir, exist_ok=True)
    with open(f'{args.out_dir}/query_to_local_selection_dict.json', 'w') as f:
        json.dump(sel_dict, f, indent=4)
    with open(f'{args.out_dir}/gen_real_error_params.json', 'w') as f:
        json.dump(params, f, indent=4)
    print(f'{len(sel_dict)} templates, {sum(len(v) for v in params.values())} querylets')
    for p in problems:
        print('PROBLEM:', p)
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
