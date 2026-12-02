"""Requests the service answers over the pipe (all read-only over the index)."""
import os
import time

from . import query as Q
from . import usn as U
from .index import DIR, FT_EPOCH, ft_now

ACTIONS = {"create": U.R_CREATE, "delete": U.R_DELETE, "rename": U.R_RENAME_NEW | U.R_RENAME_OLD,
           "modify": U.R_DATA, "meta": 0x8000 | 0x800 | 0x400 | 0x4000}


def _action(reason):
    if reason & U.R_DELETE:
        return "delete"
    if reason & U.R_CREATE:
        return "create"
    if reason & (U.R_RENAME_NEW | U.R_RENAME_OLD):
        return "rename"
    if reason & U.R_DATA:
        return "modify"
    return "meta"


def _vols(index, req):
    vols = index.ready()
    d = (req.get("drive") or "").strip().rstrip(":\\").upper()
    if d:
        vols = [v for v in vols if v.prefix[:1].upper() == d]
    return vols


def do_search(index, req):
    q = req.get("query", "")
    limit = max(0, min(int(req.get("limit", 100)), 100000))
    fields = req.get("fields") or ["path", "size", "modified"]
    t0 = time.perf_counter()
    r = Q.search(_vols(index, req), q, sort=req.get("sort", "name"), desc=bool(req.get("desc")),
                 offset=max(0, int(req.get("offset", 0))), limit=limit, fields=fields)
    r["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return r


def _agg(v, d):
    """{dir_slot: (bytes, files, dirs)} for every folder under d (inclusive), bottom-up."""
    kids, attr, size = v.kids, v.attr, v.size
    order = []
    stack = [d]
    while stack:
        x = stack.pop()
        order.append(x)
        for c in kids.get(x, ()):
            if attr[c] & DIR:
                stack.append(c)
    agg = {}
    for x in reversed(order):
        b = f = dn = 0
        for c in kids.get(x, ()):
            if attr[c] & DIR:
                cb, cf, cd = agg.get(c, (0, 0, 0))
                b += cb
                f += cf
                dn += cd + 1
            else:
                sz = size[c]
                if sz > 0:
                    b += sz
                f += 1
        agg[x] = (b, f, dn)
    return agg, order


def do_folder_sizes(index, req):
    path = req["path"]
    v = index.for_path(path)
    if v is None:
        raise ValueError("no indexed volume holds %s" % path)
    depth = max(1, int(req.get("depth", 1)))
    limit = int(req.get("limit", 50))
    t0 = time.perf_counter()
    with v.lock:
        if v.kids is None:
            v.build_kids()
        d = v.resolve(path)
        if d is None:
            raise ValueError("not in the index: %s" % path)
        agg, _order = _agg(v, d)
        level = {d: 0}
        rows = []
        stack = [d]
        while stack:
            x = stack.pop()
            lv = level[x]
            if lv >= depth:
                continue
            for c in v.kids.get(x, ()):
                if v.attr[c] & DIR:
                    level[c] = lv + 1
                    stack.append(c)
                    b, f, dn = agg.get(c, (0, 0, 0))
                    rows.append((b, c, f, dn, lv + 1))
        rows.sort(key=lambda r: r[0], reverse=True)
        tb, tf, td = agg[d]
        out = [{"path": v.fullpath(c), "bytes": b, "files": f, "folders": dn, "depth": lv}
               for b, c, f, dn, lv in rows[:limit]]
        loose = sum(v.size[c] for c in v.kids.get(d, ()) if not v.attr[c] & DIR and v.size[c] > 0)
    return {"path": v.fullpath(d), "bytes": tb, "files": tf, "folders": td, "files_directly_here_bytes": loose,
            "folders_listed": len(out), "folders_total": len(rows), "results": out,
            "ms": round((time.perf_counter() - t0) * 1000, 1)}


def do_recent(index, req):
    minutes = float(req.get("minutes", 60))
    since = req.get("cursor")
    lo = int(since) if since else ft_now() - int(minutes * 60 * 10_000_000)
    want = set()
    for a in req.get("actions") or []:
        if a not in ACTIONS:
            raise ValueError("actions: %s" % ", ".join(ACTIONS))
        want.add(a)
    contains = (req.get("contains") or "").lower()
    drive = (req.get("drive") or "").strip().rstrip(":\\").upper()
    limit = int(req.get("limit", 200))
    vols = {v.letter: v for v in index.ready()}
    out = []
    cursor = lo
    events = list(index.events)          # the journal threads append concurrently
    for ts, letter, s, reason, name, p in reversed(events):
        if ts <= lo:
            break
        cursor = max(cursor, ts)
        if drive and letter != drive:
            continue
        act = _action(reason)
        if want and act not in want:
            continue
        v = vols.get(letter)
        if v is None:
            continue
        with v.lock:
            base = v.dirpath(p) if p < len(v.names) else v.prefix + "?"
        path = (base if base.endswith("\\") else base + "\\") + name
        if contains and contains not in path.lower():
            continue
        out.append({"time": Q.ft_iso(ts), "action": act, "path": path})
        if len(out) >= limit:
            break
    newest = events[-1][0] if events else ft_now()
    return {"count": len(out), "cursor": str(max(cursor, newest)), "results": out}


def do_groups(index, req):
    """Groups of files with the same size (by=size) or name (by=name), biggest waste first."""
    by = req.get("by", "size")
    q = req.get("query", "")
    min_size = int(req.get("min_size", 1))
    limit = int(req.get("limit", 50))
    max_per = int(req.get("max_per_group", 50))
    node = Q.compile_query(q)
    groups = {}
    for v, hits in Q.select(_vols(index, req), node):
        with v.lock:
            for s in hits:
                if v.attr[s] & DIR:
                    continue
                sz = v.size[s]
                if sz < min_size:
                    continue
                key = sz if by == "size" else v.names[s].lower()
                groups.setdefault(key, []).append((v, s, sz))
    out = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        sizes = [i[2] for i in items]
        waste = sum(sizes) - max(sizes)
        out.append((waste, key, items))
    out.sort(key=lambda g: g[0], reverse=True)
    res = []
    for waste, key, items in out[:limit]:
        paths = []
        for v, s, sz in items[:max_per]:
            with v.lock:
                if v.names[s] is not None:
                    paths.append(v.fullpath(s))
        res.append({"key": key, "count": len(items), "wasted_bytes": waste, "size": items[0][2] if by == "size" else None,
                    "paths": paths})
    return {"groups_total": len(out), "groups": res}


def do_status(engine):
    index = engine.index
    vols = []
    for key, v in sorted(index.volumes.items()):
        r = {"volume": key, "backend": v.backend, "state": index.state.get(key), "entries": v.count(),
             "record_slots": len(v.names), "journal_usn": v.next_usn, "live_updates": v.letter not in engine.no_journal,
             "events_seen": v.events, "name_blob_ready": v.blob is not None, "tree_ready": v.kids is not None,
             "pending_blob_changes": len(v.dirty), "build_seconds": v.build_seconds, "error": v.error}
        if v.note:
            r["note"] = v.note
        vols.append(r)
    for key, st in sorted(index.state.items()):
        if key not in index.volumes:
            vols.append({"volume": key, "state": st})
    from . import winapi as W
    return {"version": engine.version, "pid": os.getpid(), "uptime_s": round(time.time() - index.started),
            "memory_mb": round((W.working_set() or 0) / 1048576), "volumes": vols,
            "events_buffered": len(index.events), "mode": engine.mode, "backend": engine.backend,
            "scope": "all files (raw MFT read as SYSTEM)" if engine.backend == "mft" else
                     "files this Windows account can list (no admin rights)" if engine.backend == "user" else
                     "configured folders only"}
