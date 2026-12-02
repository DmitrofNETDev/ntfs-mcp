"""The in-RAM index: one VolumeIndex per volume, columns indexed by MFT record number.

Columns are flat arrays (parent, seq, attributes, size, mtime, ctime) plus a list of names.
Name search runs over one lower-cased, newline-joined "blob" of all names with str.find /
re, so it runs at C speed. Changes since the last blob build are kept in `dirty` and
checked one by one until the blob is rebuilt in the background.
"""
import marshal
import os
import threading
import time
from array import array
from bisect import bisect_right
from collections import deque
from itertools import accumulate, compress

from . import usn as U

MASK48 = (1 << 48) - 1
FT_EPOCH = 116444736000000000
DIR = 0x10
SNAP_VERSION = 2


def ft_now():
    return int(time.time() * 10_000_000) + FT_EPOCH


def ft_from_ns(ns):
    return ns // 100 + FT_EPOCH


class VolumeIndex:
    def __init__(self, letter, kind, data, prefix=None):
        self.letter = letter.upper()
        self.kind = kind                      # mft | enum | user | scan | snapshot
        # snapshots from 1.0.x carry no backend: they were all made by the service's MFT reader
        self.backend = data.get("backend") or ("mft" if kind == "snapshot" else kind)
        self.note = None
        self.prefix = prefix or (self.letter + ":\\")
        self.names = data["names"]
        self.parent = data["parent"]
        self.seq = data["seq"]
        self.attr = data["attr"]
        self.size = data["size"]
        self.mtime = data["mtime"]
        self.ctime = data["ctime"]
        self.root = data.get("root", 5)
        self.serial = data.get("serial")
        self.journal_id = data.get("journal_id")
        self.next_usn = data.get("next_usn")
        self.lock = threading.RLock()
        self.dcache = {}
        self.kids = None
        self.blob = None
        self.bslots = None
        self.bstarts = None
        self.dirty = set()
        self.blob_time = 0.0
        self.gen = 1
        self.saved_gen = 0
        self.built_at = time.time()
        self.build_seconds = data.get("build_seconds")
        self.events = 0
        self.error = None

    # ---- basics -------------------------------------------------------------------------
    def live(self):
        return compress(range(len(self.names)), self.names)

    def count(self):
        return len(self.names) - self.names.count(None) - (1 if self.names[self.root] == "" else 0)

    def is_dir(self, s):
        return bool(self.attr[s] & DIR)

    def dirpath(self, d):
        dc = self.dcache
        c = dc.get(d)
        if c is not None:
            return c
        names, parent, root = self.names, self.parent, self.root
        chain = []
        x = d
        while x != root and x not in dc:
            if names[x] is None or len(chain) > 1024:
                return self.prefix + "?\\"     # orphan
            chain.append(x)
            nx = parent[x]
            if nx == x:
                return self.prefix + "?\\"
            x = nx
        base = self.prefix if x == root else dc[x]
        for y in reversed(chain):
            base = (base if base.endswith("\\") else base + "\\") + names[y]
            dc[y] = base
        return base if chain else (self.prefix if d == root else base)

    def fullpath(self, s):
        if s == self.root:
            return self.prefix
        b = self.dirpath(self.parent[s])
        return (b if b.endswith("\\") else b + "\\") + self.names[s]

    # ---- background structures ----------------------------------------------------------
    def build_blob(self):
        with self.lock:
            names = self.names
            slots = array("Q", compress(range(len(names)), names))
            live = list(filter(None, names))
            self.dirty = set()
        joined = "\n".join(live)
        low = joined.lower()
        if len(low) != len(joined):
            parts = []
            for x in live:
                y = x.lower()
                parts.append(y if len(y) == len(x) else x)
            low = "\n".join(parts)
        low += "\n"
        starts = array("Q", accumulate(map((1).__add__, map(len, live)), initial=0))
        with self.lock:
            self.blob, self.bslots, self.bstarts = low, slots, starts
            self.blob_time = time.time()

    def build_kids(self):
        with self.lock:
            kids = {}
            parent = self.parent
            get = kids.get
            for s in self.live():
                p = parent[s]
                lst = get(p)
                if lst is None:
                    kids[p] = [s]
                else:
                    lst.append(s)
            self.kids = kids

    def ensure_ready(self):
        if self.blob is None:
            self.build_blob()
        if self.kids is None:
            self.build_kids()

    # ---- name search over the blob ------------------------------------------------------
    def find_literal(self, t, suffix=False):
        """Slots whose lower-cased name contains t (or ends with t)."""
        if self.blob is None:
            self.build_blob()
        blob, starts, slots, dirty, names = self.blob, self.bstarts, self.bslots, self.dirty, self.names
        needle = t + "\n" if suffix else t
        find = blob.find
        out = []
        pos = find(needle)
        while pos != -1:
            k = bisect_right(starts, pos) - 1
            out.append(slots[k])
            pos = find(needle, starts[k + 1])
        if dirty:
            out = [s for s in out if s not in dirty]
            for s in dirty:
                nm = names[s] if s < len(names) else None
                if nm:
                    low = nm.lower()
                    if (low.endswith(t) if suffix else t in low):
                        out.append(s)
        return out

    def find_regex(self, rx):
        """Slots whose name may match rx (rx compiled with re.I | re.M, run on the lower-cased blob)."""
        if self.blob is None:
            self.build_blob()
        blob, starts, slots, dirty, names = self.blob, self.bstarts, self.bslots, self.dirty, self.names
        search = rx.search
        out = []
        m = search(blob)
        n = len(slots)
        while m is not None:
            k = bisect_right(starts, m.start()) - 1
            if k >= n:
                break
            out.append(slots[k])
            m = search(blob, starts[k + 1])
        if dirty:
            out = [s for s in out if s not in dirty]
            for s in dirty:
                nm = names[s] if s < len(names) else None
                if nm and search(nm) is not None:
                    out.append(s)
        return out

    # ---- tree ---------------------------------------------------------------------------
    def children(self, d):
        if self.kids is None:
            self.build_kids()
        return self.kids.get(d, ())

    def subtree(self, d):
        if self.kids is None:
            self.build_kids()
        kids, attr = self.kids, self.attr
        out = []
        stack = [d]
        while stack:
            ch = kids.get(stack.pop())
            if ch:
                out.extend(ch)
                stack.extend(c for c in ch if attr[c] & DIR)
        return out

    def resolve(self, path):
        """Slot of an absolute path on this volume, or None."""
        p = os.path.normpath(path)
        pre = self.prefix.rstrip("\\").lower()
        lp = p.lower().rstrip("\\")
        if lp == pre:
            return self.root
        if not lp.startswith(pre + "\\"):
            return None
        cur = self.root
        names = self.names
        for comp in p[len(pre) + 1:].split("\\"):
            if not comp:
                continue
            lc = comp.lower()
            nxt = None
            for c in self.children(cur):
                nm = names[c]
                if nm is not None and nm.lower() == lc:
                    nxt = c
                    break
            if nxt is None:
                return None
            cur = nxt
        return cur

    # ---- mutation (USN) -----------------------------------------------------------------
    def _grow(self, s):
        n = len(self.names)
        if s < n:
            return
        add = max(s + 1 - n, n // 16 + 1024)
        self.names.extend([None] * add)
        self.parent.extend(array("Q", bytes(8 * add)))
        self.seq.extend(array("H", bytes(2 * add)))
        self.attr.extend(array("I", bytes(4 * add)))
        self.size.extend(array("q", [-1]) * add)
        self.mtime.extend(array("q", bytes(8 * add)))
        self.ctime.extend(array("q", bytes(8 * add)))

    def _unlink(self, s):
        if self.kids is not None:
            lst = self.kids.get(self.parent[s])
            if lst:
                try:
                    lst.remove(s)
                except ValueError:
                    pass

    def remove(self, s):
        if s >= len(self.names) or self.names[s] is None:
            return
        self._unlink(s)
        if self.attr[s] & DIR:
            self.dcache.clear()
            if self.kids is not None:
                self.kids.pop(s, None)
        self.names[s] = None
        self.size[s] = -1
        self.dirty.add(s)
        self.gen += 1

    def upsert(self, s, sq, p, name, fa):
        self._grow(max(s, p))
        old = self.names[s]
        if old is not None:
            if old == name and self.parent[s] == p:
                self.attr[s] = fa
                self.seq[s] = sq
                return
            self._unlink(s)
            if self.attr[s] & DIR or fa & DIR:
                self.dcache.clear()
        self.names[s] = name
        self.parent[s] = p
        self.seq[s] = sq
        self.attr[s] = fa
        if self.kids is not None:
            self.kids.setdefault(p, []).append(s)
        self.dirty.add(s)
        self.gen += 1

    def names_needed(self, recs):
        """File references whose names the journal left out (unprivileged reads) and the index cannot supply."""
        need = []
        names, parent, seq = self.names, self.parent, self.seq
        for frn, pfrn, reason, _fa, name, _ts, _usn in recs:
            if name or reason & (U.R_DELETE | U.R_RENAME_OLD):
                continue
            s = frn & MASK48
            if s < 16:
                continue
            if (not reason & (U.R_CREATE | U.R_RENAME_NEW) and s < len(names) and names[s] is not None
                    and parent[s] == pfrn & MASK48 and seq[s] in (frn >> 48, 0)):
                continue
            need.append(frn)
        return list(dict.fromkeys(need))

    def apply_usn(self, recs, events, resolved=None):
        """Apply journal records. Returns the slots whose size/times need a refresh.

        resolved: {frn: name} for records that came without a name (unprivileged journal reads)."""
        refresh = set()
        letter = self.letter
        resolved = resolved or {}
        with self.lock:
            for frn, pfrn, reason, fa, name, ts, _usn in recs:
                s = frn & MASK48
                p = pfrn & MASK48
                if s < 16 or p == 11:
                    continue
                sq = frn >> 48
                known = s < len(self.names) and self.names[s] is not None
                if reason & U.R_DELETE:
                    if known and self.seq[s] in (sq, 0):
                        name = name or self.names[s]
                        self.remove(s)
                    refresh.discard(s)
                elif reason & U.R_RENAME_OLD:
                    continue
                elif reason & 0x10000 and known:
                    refresh.add(s)               # new hard link: keep the primary name
                    continue
                else:
                    if not name:
                        name = resolved.get(frn)
                        if name is None:
                            if not known or self.parent[s] != p:
                                continue         # not visible to this user, or already gone
                            name = self.names[s]
                    self.upsert(s, sq, p, name, fa)
                    refresh.add(s)
                if reason & U.R_CLOSE and name:
                    events.append((ts, letter, s, reason, name, p))
                    self.events += 1
        return refresh

    def refresh_meta(self, hint, slots):
        from . import winapi as W
        for s in slots:
            with self.lock:
                if s >= len(self.names) or self.names[s] is None:
                    continue
                frn = (self.seq[s] << 48) | s
            info = W.info_by_id(hint, frn)
            if info is None:
                continue
            ct, mt, fa, sz, isdir = info
            with self.lock:
                if self.names[s] is None:
                    continue
                self.ctime[s] = ct
                self.mtime[s] = mt
                self.attr[s] = fa | (DIR if isdir else 0)
                self.size[s] = -1 if isdir else sz
                self.gen += 1

    # ---- snapshot -----------------------------------------------------------------------
    def save(self, path):
        with self.lock:
            blob = marshal.dumps({
                "v": SNAP_VERSION, "letter": self.letter, "prefix": self.prefix, "root": self.root,
                "backend": self.backend, "serial": self.serial, "journal_id": self.journal_id, "next_usn": self.next_usn,
                "names": self.names, "parent": self.parent.tobytes(), "seq": self.seq.tobytes(),
                "attr": self.attr.tobytes(), "size": self.size.tobytes(), "mtime": self.mtime.tobytes(),
                "ctime": self.ctime.tobytes()})
            gen = self.gen
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
        self.saved_gen = gen

    @staticmethod
    def load(path):
        with open(path, "rb") as f:
            d = marshal.loads(f.read())
        if d.get("v") != SNAP_VERSION:
            raise ValueError("snapshot version mismatch")
        for k, code in (("parent", "Q"), ("seq", "H"), ("attr", "I"), ("size", "q"), ("mtime", "q"), ("ctime", "q")):
            a = array(code)
            a.frombytes(d[k])
            d[k] = a
        v = VolumeIndex(d["letter"], "snapshot", d, d["prefix"])
        v.saved_gen = v.gen
        return v


def scan_tree(root):
    """Index a folder tree with os.scandir (no admin, no NTFS needed). Used for dev mode and non-NTFS drives."""
    t0 = time.time()
    root = os.path.normpath(os.path.abspath(root))
    names = [""]
    parent = array("Q", [0])
    attr = array("I", [DIR])
    size = array("q", [-1])
    mtime = array("q", [0])
    ctime = array("q", [0])
    stack = [(root, 0)]
    while stack:
        d, ds = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                    isdir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                s = len(names)
                names.append(e.name)
                parent.append(ds)
                attr.append(getattr(st, "st_file_attributes", 0) | (DIR if isdir else 0))
                size.append(-1 if isdir else st.st_size)
                mtime.append(ft_from_ns(st.st_mtime_ns))
                ctime.append(ft_from_ns(getattr(st, "st_birthtime_ns", st.st_ctime_ns)))
                if isdir and not st.st_file_attributes & 0x400:   # do not follow junctions/symlinks
                    stack.append((e.path, s))
    n = len(names)
    return {"names": names, "parent": parent, "seq": array("H", bytes(2 * n)), "attr": attr, "size": size,
            "mtime": mtime, "ctime": ctime, "root": 0, "build_seconds": round(time.time() - t0, 2)}


def user_scan(letter, progress=None, stop=None):
    """Index a whole NTFS volume WITHOUT admin rights.

    Walks every folder this user can list with FileIdBothDirectoryInfo, which returns each entry's file
    reference number, so the result has the same shape as the MFT reader (columns by MFT record number) and
    the unprivileged USN journal can keep it live. Folders the user may not list are skipped.
    """
    import ctypes
    from . import winapi as W
    t0 = time.time()
    n = 1 << 16
    names = [None] * n
    parent = array("Q", bytes(8 * n))
    seq = array("H", bytes(2 * n))
    attr = array("I", bytes(4 * n))
    size = array("q", [-1]) * n
    mtime = array("q", bytes(8 * n))
    ctime = array("q", bytes(8 * n))

    def grow(s):
        nonlocal n
        add = max(s + 1 - n, n // 2)
        names.extend([None] * add)
        parent.extend(array("Q", bytes(8 * add)))
        seq.extend(array("H", bytes(2 * add)))
        attr.extend(array("I", bytes(4 * add)))
        size.extend(array("q", [-1]) * add)
        mtime.extend(array("q", bytes(8 * add)))
        ctime.extend(array("q", bytes(8 * add)))
        n += add

    ROOT = 5
    names[ROOT], parent[ROOT], attr[ROOT] = "", ROOT, DIR
    buf = ctypes.create_string_buffer(256 << 10)
    stack = [(letter + ":", ROOT)]
    count = denied = 0
    while stack:
        if stop is not None and stop.is_set():
            raise InterruptedError("stopped")
        d, ds = stack.pop()
        try:
            h = W.open_dir_list("\\\\?\\" + d + "\\")
        except OSError:
            denied += 1
            continue
        try:
            ents = W.list_dir_ids(h, buf)
        except OSError:
            denied += 1
            continue
        finally:
            W.close(h)
        for name, fid, fa, eof, ct, mt in ents:
            s = fid & MASK48
            if s < 16:
                continue
            if s >= n:
                grow(s)
            if names[s] is not None:
                continue                         # hard link seen under another folder: first name wins
            names[s] = name
            parent[s] = ds
            seq[s] = fid >> 48
            attr[s] = fa
            ctime[s] = ct
            mtime[s] = mt
            if fa & DIR:
                if not fa & 0x400:               # do not follow junctions / mount points
                    stack.append((d + "\\" + name, s))
            else:
                size[s] = eof
        count += len(ents)
        if progress is not None and count > 50000:
            progress(count)
            count = 0
    return {"names": names, "parent": parent, "seq": seq, "attr": attr, "size": size, "mtime": mtime,
            "ctime": ctime, "root": ROOT, "build_seconds": round(time.time() - t0, 2), "denied_folders": denied}


class Index:
    """All volumes plus the shared recent-changes ring."""

    def __init__(self, max_events=200_000):
        self.volumes = {}          # key (prefix) -> VolumeIndex
        self.state = {}            # key -> "scanning" | "ready" | "error: ..."
        self.events = deque(maxlen=max_events)
        self.started = time.time()

    def add(self, v):
        self.volumes[v.prefix.upper()] = v
        self.state[v.prefix.upper()] = "ready"

    def ready(self):
        """Volumes that answer queries (a volume being rescanned keeps answering from its old index)."""
        return [v for k, v in sorted(self.volumes.items())
                if self.state.get(k) == "ready" or str(self.state.get(k, "")).startswith("rescanning")]

    def building(self):
        return [k for k, st in sorted(self.state.items()) if k not in self.volumes and not str(st).startswith("error")]

    def for_path(self, path):
        lp = os.path.normpath(path).lower()
        best = None
        for v in self.ready():
            pre = v.prefix.rstrip("\\").lower()
            if lp == pre or lp.startswith(pre + "\\"):
                if best is None or len(v.prefix) > len(best.prefix):
                    best = v
        return best
