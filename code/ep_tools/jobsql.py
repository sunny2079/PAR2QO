"""Minimal parser of the JOB/PAR2QO SELECT ... FROM t AS a, ... WHERE c1 AND c2 ...
queries (RobDP): aliases, equi-join clauses, equivalence classes, and the
restriction conjuncts of each alias."""
import re


def std(alias):
    """The alias cut at its trailing digits, as RobDP m3's std_alias()."""
    return re.sub(r'\d+$', '', alias)


def _split_top_and(where):
    """Split a WHERE clause at top-level ANDs (outside quotes/parentheses)."""
    out, depth, quote, i, start = [], 0, False, 0, 0
    low = where.lower()
    while i < len(where):
        c = where[i]
        if quote:
            if c == "'":
                if i + 1 < len(where) and where[i + 1] == "'":
                    i += 1
                else:
                    quote = False
        elif c == "'":
            quote = True
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
        elif depth == 0 and low.startswith('and', i) and (i == 0 or not (where[i - 1].isalnum() or where[i - 1] == '_')) \
                and (i + 3 >= len(where) or not (where[i + 3].isalnum() or where[i + 3] == '_')) \
                and not re.search(r'\bbetween\s+\S+\s*$', _strip_strings(low[start:i])):
            out.append(where[start:i])
            start = i + 3
            i += 3
            continue
        i += 1
    out.append(where[start:])
    return [s.strip() for s in out if s.strip()]


def _strip_strings(s):
    return re.sub(r"'(?:[^']|'')*'", "''", s)


class JobQuery:
    def __init__(self, sql):
        sql = sql.strip().rstrip(';')
        m = re.search(r'\bFROM\b(.*?)\bWHERE\b(.*)$', sql, re.S | re.I)
        if not m:
            raise ValueError('no FROM ... WHERE')
        self.aliases = {}
        for table, alias in re.findall(r'(\w+)\s+AS\s+(\w+)', m.group(1), re.I):
            self.aliases[alias] = table
        self.joins = []            # (a, col_a, b, col_b)
        self.preds = {a: [] for a in self.aliases}
        for conj in _split_top_and(m.group(2)):
            jm = re.fullmatch(r'\(?\s*(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)\s*\)?', conj)
            if jm and jm.group(1) in self.aliases and jm.group(3) in self.aliases and jm.group(1) != jm.group(3):
                self.joins.append((jm.group(1), jm.group(2), jm.group(3), jm.group(4)))
                continue
            refs = {a for a in re.findall(r'\b(\w+)\.\w+', _strip_strings(conj)) if a in self.aliases}
            if len(refs) != 1:
                raise ValueError(f'conjunct with {len(refs)} aliases: {conj}')
            self.preds[refs.pop()].append(conj)
        # equivalence classes of alias.column
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for a, ca, b, cb in self.joins:
            parent[find((a, ca))] = find((b, cb))
        classes = {}
        for x in list(parent):
            classes.setdefault(find(x), set()).add(x)
        self.ecs = [c for c in classes.values()]

    def restricted(self, alias):
        return bool(self.preds[alias])

    def joined(self, a, b):
        """a and b share an equivalence class (an explicit or implied join)."""
        for ec in self.ecs:
            al = {x for x, _ in ec}
            if a in al and b in al:
                return True
        return False

    def joined_pairs(self):
        names = sorted(self.aliases)
        return [(a, b) for i, a in enumerate(names) for b in names[i + 1:] if self.joined(a, b)]
