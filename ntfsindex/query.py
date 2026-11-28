"""Search language (close to Everything's) and its evaluation over VolumeIndex objects.

  foo bar          both terms (AND)          foo|bar      either (OR)       !foo     NOT
  ( ... )          grouping                  "a b"        phrase / path with spaces
  *.py  a?c        wildcards: whole-name match
  \\src\\  D:\\AI\\     a term with a backslash matches the full path
  ext:py;js        extensions                size:>10mb  size:1mb..1gb  size:huge
  dm:today  dm:last7days  dm:>2026-11-01  dm:2026-11  dc:...   (modified / created)
  file:  folder:   type filter (also as prefix: folder:node_modules)
  infolder:"C:\\x"  in:..   anywhere under a folder        parent:"C:\\x"  direct children only
  drive:D           attrib:H (R H S A C E L ...)            len:>100   empty: (empty folder)
  case:  regex:  ww:  path:  startwith:  endwith:  wfn:    term modifiers
"""
import datetime as _dt
import os
import re
from itertools import compress

from .index import DIR, FT_EPOCH


class QueryError(ValueError):
    pass


ATTR_LETTERS = {"R": 0x1, "H": 0x2, "S": 0x4, "D": 0x10, "A": 0x20, "N": 0x80, "T": 0x100, "P": 0x200,
                "L": 0x400, "C": 0x800, "O": 0x1000, "I": 0x2000, "E": 0x4000, "U": 0x400000}


def attr_string(a):
    return "".join(k for k, m in ATTR_LETTERS.items() if a & m and k != "D")


# ---- value parsers --------------------------------------------------------------------------
UNITS = {"": 1, "b": 1, "k": 1 << 10, "kb": 1 << 10, "m": 1 << 20, "mb": 1 << 20, "g": 1 << 30, "gb": 1 << 30,
         "t": 1 << 40, "tb": 1 << 40}
SIZE_WORDS = {"empty": (0, 0), "tiny": (0, 10 << 10), "small": ((10 << 10) + 1, 100 << 10),
              "medium": ((100 << 10) + 1, 1 << 20), "large": ((1 << 20) + 1, 16 << 20),
              "huge": ((16 << 20) + 1, 128 << 20), "gigantic": ((128 << 20) + 1, 1 << 62)}
MAXV = 1 << 62


def _num(s):
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?b?)\s*", s.lower())
    if not m:
        raise QueryError("bad size: %r" % s)
    return int(float(m.group(1)) * UNITS[m.group(2)])


def _ops(value, single, lo_of, hi_of):
    v = value.strip()
    if ".." in v:
        a, b = v.split("..", 1)
        return (lo_of(a) if a else -MAXV), (hi_of(b) if b else MAXV)
    for op in (">=", "<=", ">", "<", "="):
        if v.startswith(op):
            x = v[len(op):]
            return {">=": (lo_of(x), MAXV), "<=": (-MAXV, hi_of(x)), ">": (hi_of(x) + 1, MAXV),
                    "<": (-MAXV, lo_of(x) - 1), "=": (lo_of(x), hi_of(x))}[op]
    return single(v)


def parse_size(value):
    v = value.strip().lower()
    if v in SIZE_WORDS:
        return SIZE_WORDS[v]
    return _ops(v, lambda x: (_num(x), _num(x)), _num, _num)


def _ft(dt):
    return int(dt.timestamp() * 10_000_000) + FT_EPOCH


def _period(s):
    s = s.strip().lower()
    now = _dt.datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = _dt.timedelta(days=1)
    if s in ("today",):
        return today, today + day
    if s == "yesterday":
        return today - day, today
    if s in ("thisweek", "week"):
        st = today - _dt.timedelta(days=today.weekday())
        return st, st + 7 * day
    if s == "lastweek":
        st = today - _dt.timedelta(days=today.weekday() + 7)
        return st, st + 7 * day
    if s in ("thismonth", "month"):
        st = today.replace(day=1)
        return st, (st + 32 * day).replace(day=1)
    if s == "lastmonth":
        en = today.replace(day=1)
        return (en - day).replace(day=1), en
    if s in ("thisyear", "year"):
        return today.replace(month=1, day=1), today.replace(year=today.year + 1, month=1, day=1)
    if s == "lastyear":
        return today.replace(year=today.year - 1, month=1, day=1), today.replace(month=1, day=1)
    m = re.fullmatch(r"(?:last|past)(\d*)(s|sec|secs|seconds?|mins?|minutes?|h|hours?|d|days?|w|weeks?|mon|months?|y|years?)", s)
    if m:
        n = int(m.group(1) or 1)
        u = m.group(2)
        if u.startswith("s"):
            delta = _dt.timedelta(seconds=n)
        elif u.startswith("mi"):
            delta = _dt.timedelta(minutes=n)
        elif u.startswith("h"):
            delta = _dt.timedelta(hours=n)
        elif u.startswith("d"):
            delta = _dt.timedelta(days=n)
        elif u.startswith("w"):
            delta = _dt.timedelta(weeks=n)
        elif u.startswith("mo"):
            delta = _dt.timedelta(days=30 * n)
        else:
            delta = _dt.timedelta(days=365 * n)
        return now - delta, now + _dt.timedelta(seconds=1)
    for fmt, step in (("%Y-%m-%dT%H:%M:%S", "s"), ("%Y-%m-%d %H:%M:%S", "s"), ("%Y-%m-%dT%H:%M", "m"),
                      ("%Y-%m-%d %H:%M", "m"), ("%Y-%m-%d", "d"), ("%Y-%m", "M"), ("%Y", "Y"),
                      ("%d/%m/%Y", "d"), ("%d.%m.%Y", "d")):
        try:
            d = _dt.datetime.strptime(s.upper() if "T" in fmt else s, fmt)
        except ValueError:
            continue
        if step == "s":
            return d, d + _dt.timedelta(seconds=1)
        if step == "m":
            return d, d + _dt.timedelta(minutes=1)
        if step == "d":
            return d, d + day
        if step == "M":
            return d, (d + 32 * day).replace(day=1)
        return d, d.replace(year=d.year + 1)
    raise QueryError("bad date: %r" % s)


def parse_date(value):
    lo_of = lambda x: _ft(_period(x)[0])
    hi_of = lambda x: _ft(_period(x)[1]) - 1
    return _ops(value, lambda x: (lo_of(x), hi_of(x)), lo_of, hi_of)


def _range_int(value):
    f = lambda x: int(x)
    return _ops(value, lambda x: (int(x), int(x)), f, f)


# ---- AST ------------------------------------------------------------------------------------
class Node:
    rank = 99

    def seed(self, v):
        return None

    def pred(self, v):
        raise NotImplementedError


def _wild_to_re(t):
    out = []
    for ch in t:
        out.append("[^\n]*" if ch == "*" else "[^\n]" if ch == "?" else re.escape(ch))
    return "".join(out)


class Name(Node):
    def __init__(self, text, case=False, regex=False, ww=False, path=False, whole=False, start=False, end=False):
        if not path and not regex and ("\\" in text or ("/" in text and re.match(r"^[A-Za-z]:/", text))):
            path = True
        if path and not regex:
            text = text.replace("/", "\\")
        self.text, self.case, self.path = text, case, path
        self.lit = None
        self.rx = None
        self.frag = None
        self.seed_rx = None
        pat = None
        wild = not regex and ("*" in text or "?" in text)
        if regex:
            pat = text
        elif wild:
            pat = "^" + _wild_to_re(text) + "$"
        elif ww:
            pat = r"(?<!\w)" + re.escape(text) + r"(?!\w)"
        elif whole:
            pat = "^" + re.escape(text) + "$"
        elif start:
            pat = "^" + re.escape(text)
        elif end:
            pat = re.escape(text) + "$"
        else:
            self.lit = text if case else text.lower()
        flags = 0 if case else re.I
        if pat is not None:
            try:
                self.rx = re.compile(pat, flags)
            except re.error as e:
                raise QueryError("bad regex %r: %s" % (text, e))
        if not path:
            if self.lit is not None:
                self.frag = self.lit.lower()
            elif not regex:
                frags = [f for f in re.split(r"[*?]", text) if f]
                if frags:
                    self.frag = max(frags, key=len).lower()
            elif not case:
                try:
                    self.seed_rx = re.compile(text, re.I | re.M)
                except re.error:
                    self.seed_rx = None
        if self.frag:
            self.rank = 2 if len(self.frag) >= 3 else 4
        elif self.seed_rx is not None:
            self.rank = 5

    def seed(self, v):
        if self.frag:
            return v.find_literal(self.frag)
        if self.seed_rx is not None:
            return v.find_regex(self.seed_rx)
        return None

    def pred(self, v):
        get = v.fullpath if self.path else v.names.__getitem__
        lit = self.lit
        if lit is not None:
            if self.case:
                return lambda s: lit in get(s)
            return lambda s: lit in get(s).lower()
        search = self.rx.search
        return lambda s: search(get(s)) is not None


class Ext(Node):
    rank = 3

    def __init__(self, value):
        self.exts = [e.strip().lstrip(".").lower() for e in re.split(r"[;,|]", value) if e.strip()]

    def seed(self, v):
        if not self.exts:
            return None
        out = []
        for e in self.exts:
            out.extend(v.find_literal("." + e, suffix=True))
        return list(dict.fromkeys(out)) if len(self.exts) > 1 else out

    def pred(self, v):
        names, attr = v.names, v.attr
        if not self.exts:
            return lambda s: not attr[s] & DIR and "." not in names[s]
        suf = tuple("." + e for e in self.exts)
        return lambda s: not attr[s] & DIR and names[s].lower().endswith(suf)


class Range(Node):
    rank = 6

    def __init__(self, col, lo, hi):
        self.col, self.lo, self.hi = col, lo, hi

    def seed(self, v):
        col = getattr(v, self.col)
        lo, hi = self.lo, self.hi
        names = v.names
        if self.col == "size":
            lo = max(lo, 0)
        return [s for s in compress(range(len(names)), map(lambda x: lo <= x <= hi, col)) if names[s]]

    def pred(self, v):
        col = getattr(v, self.col)
        lo, hi = self.lo, self.hi
        if self.col == "size":
            lo = max(lo, 0)
        return lambda s: lo <= col[s] <= hi


class Type(Node):
    def __init__(self, kind):
        self.kind = kind

    def pred(self, v):
        attr = v.attr
        if self.kind == "folder":
            return lambda s: bool(attr[s] & DIR)
        return lambda s: not attr[s] & DIR


class InFolder(Node):
    def __init__(self, path, direct=False):
        p = path.replace("/", "\\")
        if re.fullmatch(r"[A-Za-z]:", p):
            p += "\\"
        self.path = os.path.normpath(p)
        self.direct = direct
        self.rank = 0 if direct else 1
        self._cache = {}

    def _dir(self, v):
        if id(v) not in self._cache:
            self._cache[id(v)] = v.resolve(self.path)
        return self._cache[id(v)]

    def seed(self, v):
        d = self._dir(v)
        if d is None:
            return []
        if self.direct:
            return list(v.children(d))
        return v.subtree(d)

    def pred(self, v):
        d = self._dir(v)
        if d is None:
            return lambda s: False
        parent = v.parent
        if self.direct:
            return lambda s: parent[s] == d
        memo = {d: True, v.root: False}

        def under(s):
            x = parent[s]
            chain = []
            while x not in memo:
                chain.append(x)
                nx = parent[x]
                if nx == x or len(chain) > 1024:
                    break
                x = nx
            r = memo.get(x, False)
            for c in chain:
                memo[c] = r
            return r
        return under


class Drive(Node):
    def __init__(self, letter):
        self.letter = letter.strip().rstrip(":\\").upper()[:1]

    def seed(self, v):
        return [] if v.prefix[:1].upper() != self.letter else None

    @property
    def rank(self):
        return 98

    def pred(self, v):
        ok = v.prefix[:1].upper() == self.letter
        return lambda s: ok


class Attrib(Node):
    def __init__(self, value):
        mask = 0
        for ch in value.upper():
            if ch not in ATTR_LETTERS:
                raise QueryError("unknown attribute letter %r (use %s)" % (ch, "".join(ATTR_LETTERS)))
            mask |= ATTR_LETTERS[ch]
        self.mask = mask

    def pred(self, v):
        attr, m = v.attr, self.mask
        return lambda s: attr[s] & m == m


class Len(Node):
    def __init__(self, value):
        self.lo, self.hi = _range_int(value)

    def pred(self, v):
        names, lo, hi = v.names, self.lo, self.hi
        return lambda s: lo <= len(names[s]) <= hi


class Empty(Node):
    def pred(self, v):
        attr = v.attr
        return lambda s: bool(attr[s] & DIR) and not v.children(s)


class All(Node):
    def pred(self, v):
        return lambda s: True


class And(Node):
    def __init__(self, items):
        self.items = items

    @property
    def rank(self):
        return min(i.rank for i in self.items)

    def seed(self, v):
        for it in sorted(self.items, key=lambda i: i.rank):
            if it.rank >= 99:
                break
            sd = it.seed(v)
            if sd is not None:
                return sd
        return None

    def pred(self, v):
        fs = [i.pred(v) for i in self.items]
        if len(fs) == 2:
            a, b = fs
            return lambda s: a(s) and b(s)
        return lambda s: all(f(s) for f in fs)


class Or(Node):
    def __init__(self, items):
        self.items = items

    @property
    def rank(self):
        return max(i.rank for i in self.items)

    def seed(self, v):
        out = {}
        for it in self.items:
            sd = it.seed(v)
            if sd is None:
                return None
            out.update(dict.fromkeys(sd))
        return list(out)

    def pred(self, v):
        fs = [i.pred(v) for i in self.items]
        return lambda s: any(f(s) for f in fs)


class Not(Node):
    def __init__(self, item):
        self.item = item

    def pred(self, v):
        f = self.item.pred(v)
        return lambda s: not f(s)


# ---- parser ---------------------------------------------------------------------------------
MODIFIERS = {"case", "nocase", "regex", "ww", "wholeword", "path", "nopath", "wfn", "wholefilename", "file", "files",
             "folder", "folders", "startwith", "endwith"}
FUNCS = {"ext", "size", "dm", "datemodified", "modified", "dc", "datecreated", "created", "infolder", "in", "parent",
         "drive", "attrib", "attr", "attributes", "len", "empty", "type"}


def tokenize(q):
    toks = []
    i, n = 0, len(q)
    while i < n:
        c = q[i]
        if c.isspace():
            i += 1
            continue
        if c == "|":
            toks.append(("OR", None))
            i += 1
            continue
        if c == "(":
            toks.append(("(", None))
            i += 1
            continue
        if c == ")":
            toks.append((")", None))
            i += 1
            continue
        if c == "!":
            toks.append(("NOT", None))
            i += 1
            continue
        buf = []
        quoted = False
        while i < n:
            c = q[i]
            if c == '"':
                quoted = not quoted
                i += 1
                continue
            if not quoted and (c.isspace() or (c in "|)" and not "".join(buf[:6]).lower() == "regex:")):
                break
            buf.append(c)
            i += 1
        toks.append(("W", "".join(buf)))
    return toks


def _atom(word):
    mods = set()
    w = word
    while True:
        m = re.match(r"^([A-Za-z]+):(.*)$", w, re.S)
        if not m:
            break
        key = m.group(1).lower()
        if key in MODIFIERS:
            mods.add(key)
            w = m.group(2)
            continue
        if key in FUNCS:
            node = _func(key, m.group(2))
            return _wrap(node, mods)
        break
    if not w:
        node = All()
    elif re.fullmatch(r"[A-Za-z]:\\?", w):
        node = Drive(w)
    elif re.match(r"^[A-Za-z]:[\\/]", w) and not any(ch in w for ch in "*?") and "regex" not in mods:
        node = _path_prefix(w)
    else:
        node = Name(w, case="case" in mods, regex="regex" in mods, ww=bool(mods & {"ww", "wholeword"}),
                    path="path" in mods, whole=bool(mods & {"wfn", "wholefilename"}),
                    start="startwith" in mods, end="endwith" in mods)
    return _wrap(node, mods)


def _path_prefix(w):
    """`D:\\AI\\models` = everything whose full path starts with that text."""
    p = w.replace("/", "\\")
    if p.endswith("\\"):
        return InFolder(p)
    head, tail = p.rsplit("\\", 1)
    folder = InFolder(head + "\\")
    whole = os.path.normpath(p).lower()

    class Prefix(Node):
        rank = 1

        def seed(self, v):
            return folder.seed(v)

        def pred(self, v):
            fp = v.fullpath
            return lambda s: fp(s).lower().startswith(whole)
    return Prefix()


def _wrap(node, mods):
    if mods & {"file", "files"}:
        return And([Type("file"), node]) if not isinstance(node, All) else Type("file")
    if mods & {"folder", "folders"}:
        return And([Type("folder"), node]) if not isinstance(node, All) else Type("folder")
    return node


def _func(key, val):
    if key == "ext":
        return Ext(val)
    if key == "size":
        return Range("size", *parse_size(val))
    if key in ("dm", "datemodified", "modified"):
        return Range("mtime", *parse_date(val))
    if key in ("dc", "datecreated", "created"):
        return Range("ctime", *parse_date(val))
    if key in ("infolder", "in"):
        return InFolder(val)
    if key == "parent":
        return InFolder(val, direct=True)
    if key == "drive":
        return Drive(val)
    if key in ("attrib", "attr", "attributes"):
        return Attrib(val)
    if key == "len":
        return Len(val)
    if key == "empty":
        return Empty()
    if key == "type":
        return Type("folder" if val.lower().startswith(("folder", "dir")) else "file")
    raise QueryError(key)


class _Parser:
    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self):
        return self.t[self.i][0] if self.i < len(self.t) else None

    def and_(self):
        items = []
        while self.peek() not in (None, ")"):
            if self.peek() == "OR":
                self.i += 1
                continue
            items.append(self.or_())
        if not items:
            return All()
        return items[0] if len(items) == 1 else And(items)

    def or_(self):
        items = [self.unary()]
        while self.peek() == "OR":
            self.i += 1
            if self.peek() in (None, ")"):
                break
            items.append(self.unary())
        return items[0] if len(items) == 1 else Or(items)

    def unary(self):
        k = self.peek()
        if k == "NOT":
            self.i += 1
            return Not(self.unary())
        if k == "(":
            self.i += 1
            n = self.and_()
            if self.peek() == ")":
                self.i += 1
            return n
        if k == "W":
            w = self.t[self.i][1]
            self.i += 1
            return _atom(w)
        raise QueryError("unexpected %r" % k)


def compile_query(q):
    p = _Parser(tokenize(q or ""))
    node = p.and_()
    if p.i < len(p.t):
        raise QueryError("unbalanced ')'")
    return node


# ---- execution ------------------------------------------------------------------------------
def ft_iso(ft):
    if not ft or ft <= FT_EPOCH:
        return None
    try:
        return _dt.datetime.fromtimestamp((ft - FT_EPOCH) / 1e7).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


SORTS = {"name", "path", "size", "modified", "dm", "created", "dc", "ext"}


def _key(v, sort):
    names = v.names
    if sort == "name":
        return lambda s: names[s].lower()
    if sort == "path":
        fp = v.fullpath
        return lambda s: fp(s).lower()
    if sort == "size":
        size = v.size
        return lambda s: size[s]
    if sort in ("modified", "dm"):
        mt = v.mtime
        return lambda s: mt[s]
    if sort in ("created", "dc"):
        ct = v.ctime
        return lambda s: ct[s]
    if sort == "ext":
        return lambda s: (os.path.splitext(names[s])[1].lower(), names[s].lower())
    raise QueryError("sort must be one of %s" % ", ".join(sorted(SORTS)))


def row(v, s, fields):
    a = v.attr[s]
    isdir = bool(a & DIR)
    path = v.fullpath(s)
    r = {}
    for f in fields:
        if f == "path":
            r["path"] = path + ("\\" if isdir and not path.endswith("\\") else "")
        elif f == "name":
            r["name"] = v.names[s]
        elif f == "type":
            r["type"] = "dir" if isdir else "file"
        elif f == "size":
            if not isdir and v.size[s] >= 0:
                r["size"] = v.size[s]
        elif f == "modified":
            r["modified"] = ft_iso(v.mtime[s])
        elif f == "created":
            r["created"] = ft_iso(v.ctime[s])
        elif f == "attrs":
            r["attrs"] = attr_string(a)
    return r


def select(volumes, node):
    """[(volume, [slots])] matching node."""
    out = []
    for v in volumes:
        with v.lock:
            sd = node.seed(v)
            f = node.pred(v)
            names = v.names
            it = sd if sd is not None else v.live()
            hits = [s for s in it if s < len(names) and names[s] and f(s)]
        out.append((v, hits))
    return out


def search(volumes, q, sort="name", desc=False, offset=0, limit=100, fields=("path", "size", "modified")):
    node = compile_query(q)
    if sort not in SORTS:
        raise QueryError("sort must be one of %s" % ", ".join(sorted(SORTS)))
    keyed = []
    total = 0
    want = offset + limit
    import heapq
    for v, hits in select(volumes, node):
        total += len(hits)
        if limit <= 0 or not hits:
            continue
        with v.lock:
            k = _key(v, sort)
            if len(hits) > want * 4 and want < 5000:
                pick = (heapq.nlargest if desc else heapq.nsmallest)(want, hits, key=k)
            else:
                pick = hits
            keyed.extend((k(s), i, v, s) for i, s in enumerate(pick))
    keyed.sort(key=lambda t: t[0], reverse=desc)
    page = keyed[offset:offset + limit] if limit > 0 else []
    rows = []
    for _k, _i, v, s in page:
        with v.lock:
            if v.names[s] is not None:
                rows.append(row(v, s, fields))
    return {"total": total, "offset": offset, "count": len(rows), "results": rows}
