"""File operations for the MCP server. They run in the caller's user context, never as SYSTEM."""
import base64
import ctypes
import datetime as _dt
import difflib
import filecmp
import fnmatch
import hashlib
import mimetypes
import os
import re
import shutil
import stat as _stat
import subprocess
import tarfile
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as wt

from . import winapi as W


class ToolError(Exception):
    pass


# ---- paths and guards ---------------------------------------------------------------------------
def P(p):
    if not p or not isinstance(p, str):
        raise ToolError("path required")
    p = os.path.expandvars(os.path.expanduser(p.strip().strip('"')))
    p = p.replace("/", "\\")
    if not os.path.isabs(p) or (len(p) >= 2 and p[1] != ":" and not p.startswith("\\\\")):
        raise ToolError("absolute path required (e.g. C:\\x\\y): %r" % p)
    if re.fullmatch(r"[A-Za-z]:", p):
        p += "\\"
    return os.path.normpath(p)


def _norm(p):
    return os.path.normcase(os.path.abspath(p)).rstrip("\\")


def _protected():
    env = os.environ
    exact = {env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("ProgramData"), env.get("USERPROFILE"),
             env.get("APPDATA"), env.get("LOCALAPPDATA"), os.path.join(env.get("SystemDrive", "C:") + "\\", "Users"),
             os.path.join(env.get("USERPROFILE", ""), ".claude")}
    return {_norm(x) for x in exact if x}


def guard(p, op="modify"):
    n = _norm(p)
    if len(n) <= 2:
        raise ToolError("refusing to %s a drive root: %s" % (op, p))
    win = _norm(os.environ.get("SystemRoot", r"C:\Windows"))
    if n == win or n.startswith(win + "\\"):
        raise ToolError("refusing to %s inside the Windows folder: %s" % (op, p))
    if n in _protected():
        raise ToolError("refusing to %s a protected folder: %s" % (op, p))
    parts = n.split("\\")
    if "system volume information" in parts or "$recycle.bin" in parts:
        raise ToolError("refusing to %s system data: %s" % (op, p))


def iso(ts):
    try:
        return _dt.datetime.fromtimestamp(ts).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def parse_time(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if str(v).lower() == "now":
        return _dt.datetime.now().timestamp()
    return _dt.datetime.fromisoformat(str(v)).timestamp()


ATTR = {"readonly": 0x1, "hidden": 0x2, "system": 0x4, "archive": 0x20, "not_indexed": 0x2000, "temporary": 0x100}
ATTR_LETTERS = {"R": 0x1, "H": 0x2, "S": 0x4, "D": 0x10, "A": 0x20, "T": 0x100, "P": 0x200, "L": 0x400, "C": 0x800,
                "O": 0x1000, "I": 0x2000, "E": 0x4000}

GetFileAttributesW = W._fn(W.k32, "GetFileAttributesW", wt.DWORD, wt.LPCWSTR)
SetFileAttributesW = W._fn(W.k32, "SetFileAttributesW", wt.BOOL, wt.LPCWSTR, wt.DWORD)
GetCompressedFileSizeW = W._fn(W.k32, "GetCompressedFileSizeW", wt.DWORD, wt.LPCWSTR, ctypes.POINTER(wt.DWORD))
SetFileTime = W._fn(W.k32, "SetFileTime", wt.BOOL, W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


def attr_letters(a):
    return "".join(k for k, m in ATTR_LETTERS.items() if a & m and k != "D")


# ---- text helpers -------------------------------------------------------------------------------
def is_binary(b):
    return b"\x00" in b[:8192] and not (b[:2] in (b"\xff\xfe", b"\xfe\xff"))


def decode(b, encoding=None):
    """(text, encoding, has_bom)."""
    if encoding:
        return b.decode(encoding, errors="replace"), encoding, False
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", errors="replace"), "utf-8", True
    if b.startswith(b"\xff\xfe"):
        return b[2:].decode("utf-16-le", errors="replace"), "utf-16-le", True
    if b.startswith(b"\xfe\xff"):
        return b[2:].decode("utf-16-be", errors="replace"), "utf-16-be", True
    try:
        return b.decode("utf-8"), "utf-8", False
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="replace"), "cp1252", False


BOMS = {"utf-8": b"\xef\xbb\xbf", "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}


def encode(text, encoding, bom):
    low = (encoding or "utf-8").lower().replace("_", "-")
    enc = {"utf-16": "utf-16-le", "utf16": "utf-16-le", "utf8": "utf-8", "utf-8-sig": "utf-8"}.get(low, low)
    if low in ("utf-8-sig", "utf-16", "utf16"):
        bom = True                               # plain "utf-16" means little-endian with a BOM, as Windows writes it
    try:
        "".encode(enc)
    except LookupError:
        raise ToolError("unknown encoding %r" % encoding)
    data = text.encode(enc)
    return (BOMS.get(enc, b"") if bom else b"") + data


def newline_style(t):
    crlf = t.count("\r\n")
    lf = t.count("\n") - crlf
    return "crlf" if crlf > lf else "lf" if lf else "none"


def set_newlines(t, style):
    if style in (None, "keep"):
        return t
    t = t.replace("\r\n", "\n")
    return t.replace("\n", "\r\n") if style == "crlf" else t


def read_text(path, max_bytes=50 << 20):
    size = os.path.getsize(path)
    if size > max_bytes:
        raise ToolError("file is %d bytes; over the %d byte limit for text operations" % (size, max_bytes))
    with open(path, "rb") as f:
        b = f.read()
    if is_binary(b):
        raise ToolError("binary file: %s" % path)
    return decode(b)


def write_bytes(path, data, make_parents=True):
    if make_parents:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


# ---- read / write / edit ----------------------------------------------------------------------
def read_file(path, offset=1, limit=2000, tail=None, encoding=None, mode="text", byte_offset=0, byte_length=65536,
              numbered=False, max_chars=200000):
    p = P(path)
    if not os.path.isfile(p):
        raise ToolError("not a file: %s" % p)
    size = os.path.getsize(p)
    if mode in ("hex", "base64"):
        with open(p, "rb") as f:
            f.seek(int(byte_offset))
            b = f.read(min(int(byte_length), 4 << 20))
        body = b.hex(" ", 1) if mode == "hex" else base64.b64encode(b).decode()
        return {"path": p, "size": size, "byte_offset": byte_offset, "bytes": len(b), mode: body}
    with open(p, "rb") as f:
        head = f.read(8192)
    if is_binary(head) and not encoding:
        return {"path": p, "size": size, "binary": True, "mime": mimetypes.guess_type(p)[0],
                "hint": "binary file: use mode=hex or mode=base64 with byte_offset/byte_length"}
    text, enc, bom = read_text(p)
    lines = text.splitlines(keepends=True)
    total = len(lines)
    if tail:
        start = max(0, total - int(tail))
        sel = lines[start:]
    else:
        start = max(0, int(offset) - 1)
        sel = lines[start:start + int(limit)]
    if numbered:
        body = "".join("%6d\t%s" % (start + i + 1, ln) for i, ln in enumerate(sel))
    else:
        body = "".join(sel)
    truncated = len(body) > max_chars
    return {"path": p, "size": size, "encoding": enc, "bom": bom, "newline": newline_style(text[:200000]),
            "total_lines": total, "from_line": start + 1, "to_line": start + len(sel),
            "truncated": truncated, "content": body[:max_chars]}


def write_file(path, content="", mode="overwrite", encoding="utf-8", bom=False, newline="keep", is_base64=False,
               make_parents=True):
    p = P(path)
    exists = os.path.exists(p)
    if exists and os.path.isdir(p):
        raise ToolError("is a folder: %s" % p)
    if mode == "create" and exists:
        raise ToolError("exists (mode=create): %s" % p)
    if exists and mode in ("overwrite", "append"):
        guard(p, "write")
    if is_base64:
        data = base64.b64decode(content)
    else:
        if newline == "keep" and exists and mode == "overwrite":
            try:
                old, oenc, obom = read_text(p)
                st = newline_style(old)
                if st == "crlf":
                    content = set_newlines(content, "crlf")
            except ToolError:
                pass
        else:
            content = set_newlines(content, newline)
        data = encode(content, encoding, bom and mode != "append")
    if make_parents:
        os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "ab" if mode == "append" else "wb") as f:
        f.write(data)
    return {"path": p, "bytes_written": len(data), "mode": mode, "created": not exists}


def _diff(a, b, name, context=3, cap=6000):
    d = "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), name, name, n=context))
    return d if len(d) <= cap else d[:cap] + "\n... (diff truncated)"


def edit_file(path, edits, dry_run=False):
    p = P(path)
    guard(p, "edit")
    text, enc, bom = read_text(p)
    crlf = newline_style(text) == "crlf"
    new = text
    report = []
    for i, e in enumerate(edits):
        old_s, new_s = e.get("old", ""), e.get("new", "")
        if e.get("regex"):
            flags = 0 if e.get("case", True) else re.I
            rx = re.compile(old_s, flags | re.M)
            new, n = rx.subn(new_s, new, count=0 if e.get("all") else 1)
        else:
            if crlf and "\r\n" not in old_s:
                old_s, new_s = old_s.replace("\n", "\r\n"), new_s.replace("\n", "\r\n")
            n = new.count(old_s) if old_s else 0
            if n == 0:
                raise ToolError("edit %d: text not found" % (i + 1))
            if n > 1 and not e.get("all"):
                raise ToolError("edit %d: text occurs %d times; add context or set all=true" % (i + 1, n))
            new = new.replace(old_s, new_s)
        report.append({"edit": i + 1, "replacements": n})
    diff = _diff(text, new, p)
    if not dry_run and new != text:
        write_bytes(p, encode(new, enc, bom), make_parents=False)
    return {"path": p, "changed": new != text, "dry_run": dry_run, "edits": report, "diff": diff}


def convert(paths, encoding=None, newline=None, bom=None, dry_run=False):
    out = []
    for raw in paths:
        p = P(raw)
        guard(p, "convert")
        text, enc, has_bom = read_text(p)
        t2 = set_newlines(text, newline) if newline else text
        enc2 = encoding or enc
        bom2 = has_bom if bom is None else bom
        data = encode(t2, enc2, bom2)
        if not dry_run:
            write_bytes(p, data, False)
        out.append({"path": p, "from": {"encoding": enc, "bom": has_bom, "newline": newline_style(text)},
                    "to": {"encoding": enc2, "bom": bom2, "newline": newline_style(t2)}})
    return {"dry_run": dry_run, "results": out}


# ---- listing / stat -----------------------------------------------------------------------------
def _entry(path, st, name=None):
    isdir = _stat.S_ISDIR(st.st_mode)
    a = getattr(st, "st_file_attributes", 0)
    r = {"name": name or os.path.basename(path), "type": "dir" if isdir else ("link" if a & 0x400 else "file")}
    if not isdir:
        r["size"] = st.st_size
    r["modified"] = iso(st.st_mtime)
    if a & 0x6:
        r["attrs"] = attr_letters(a)
    return r


def list_dir(path, pattern=None, depth=1, hidden=True, sort="name", desc=False, dirs_first=True, limit=1000,
             fmt="json"):
    root = P(path)
    if not os.path.isdir(root):
        raise ToolError("not a folder: %s" % root)
    rows = []
    stack = [(root, 0)]
    pats = [x.strip() for x in (pattern or "").split(";") if x.strip()]
    truncated = False
    while stack:
        d, lv = stack.pop()
        try:
            ents = list(os.scandir(d))
        except OSError as e:
            rows.append({"name": os.path.relpath(d, root), "error": str(e)})
            continue
        for e in ents:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            a = getattr(st, "st_file_attributes", 0)
            if not hidden and a & 0x2:
                continue
            isdir = e.is_dir(follow_symlinks=False)
            rel = os.path.relpath(e.path, root)
            if not pats or any(fnmatch.fnmatch(e.name.lower(), x.lower()) for x in pats):
                rows.append(_entry(e.path, st, rel))
            if isdir and lv + 1 < int(depth) and not a & 0x400:
                stack.append((e.path, lv + 1))
        if len(rows) > 200000:
            truncated = True
            break
    keyf = {"name": lambda r: r["name"].lower(), "size": lambda r: r.get("size", -1),
            "modified": lambda r: r.get("modified") or "", "type": lambda r: (r["type"], r["name"].lower())}.get(sort)
    if keyf is None:
        raise ToolError("sort: name|size|modified|type")
    rows.sort(key=keyf, reverse=desc)
    if dirs_first:
        rows.sort(key=lambda r: r.get("type") != "dir")
    total = len(rows)
    rows = rows[:int(limit)]
    if fmt == "tree":
        lines = [root]
        for r in sorted(rows, key=lambda r: r["name"].lower()):
            lvl = r["name"].count("\\")
            lines.append("  " * lvl + ("[%s]" % os.path.basename(r["name"]) if r["type"] == "dir" else
                                       "%s (%s)" % (os.path.basename(r["name"]), human(r.get("size", 0)))))
        return {"path": root, "total": total, "tree": "\n".join(lines)}
    return {"path": root, "total": total, "shown": len(rows), "truncated": truncated or total > len(rows), "entries": rows}


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024


def streams_of(path):
    class WIN32_FIND_STREAM_DATA(ctypes.Structure):
        _fields_ = [("StreamSize", ctypes.c_longlong), ("cStreamName", ctypes.c_wchar * 296)]
    ffs = W._fn(W.k32, "FindFirstStreamW", W.HANDLE, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(WIN32_FIND_STREAM_DATA), wt.DWORD)
    fns = W._fn(W.k32, "FindNextStreamW", wt.BOOL, W.HANDLE, ctypes.POINTER(WIN32_FIND_STREAM_DATA))
    fc = W._fn(W.k32, "FindClose", wt.BOOL, W.HANDLE)
    d = WIN32_FIND_STREAM_DATA()
    h = ffs(path, 0, ctypes.byref(d), 0)
    if h is None or h == W.INVALID_HANDLE_VALUE:
        return []
    out = []
    try:
        while True:
            name = d.cStreamName
            if name != "::$DATA":
                out.append({"name": name.split(":")[1], "size": d.StreamSize})
            if not fns(h, ctypes.byref(d)):
                break
    finally:
        fc(h)
    return out


def _owner(path):
    env = dict(os.environ, NTFSMCP_P=path)
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "(Get-Acl -LiteralPath $env:NTFSMCP_P).Owner"], capture_output=True, text=True, env=env, timeout=30)
    return r.stdout.strip() or None


def stat(paths, owner=False, folder_size=None):
    out = []
    for raw in paths:
        p = P(raw)
        try:
            st = os.lstat(p)
        except OSError as e:
            out.append({"path": p, "exists": False, "error": str(e)})
            continue
        a = getattr(st, "st_file_attributes", 0)
        isdir = _stat.S_ISDIR(st.st_mode)
        r = {"path": p, "exists": True, "type": "dir" if isdir else "file", "attrs": attr_letters(a),
             "created": iso(getattr(st, "st_birthtime", st.st_ctime)), "modified": iso(st.st_mtime),
             "accessed": iso(st.st_atime), "file_id": st.st_ino, "links": st.st_nlink}
        if not isdir:
            r["size"] = st.st_size
            hi = wt.DWORD(0)
            lo = GetCompressedFileSizeW(p, ctypes.byref(hi))
            if lo != 0xFFFFFFFF:
                r["size_on_disk"] = (hi.value << 32) | lo
            r["mime"] = mimetypes.guess_type(p)[0]
        if a & 0x400:
            r["reparse_tag"] = hex(getattr(st, "st_reparse_tag", 0))
            try:
                r["link_target"] = os.readlink(p)
            except OSError:
                pass
        if isdir:
            try:
                ents = list(os.scandir(p))
                r["children"] = {"dirs": sum(e.is_dir(follow_symlinks=False) for e in ents),
                                 "files": sum(not e.is_dir(follow_symlinks=False) for e in ents)}
            except OSError as e:
                r["children_error"] = str(e)
            if folder_size:
                try:
                    fs = folder_size(p)
                    r["recursive"] = {"bytes": fs["bytes"], "files": fs["files"], "folders": fs["folders"]}
                except Exception as e:           # noqa: BLE001
                    r["recursive_error"] = str(e)
        s = streams_of(p)
        if s:
            r["streams"] = s
        if owner:
            r["owner"] = _owner(p)
        out.append(r)
    return {"results": out}


# ---- copy / move / delete -----------------------------------------------------------------------
def _unique(dst):
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(dst)
    i = 1
    while os.path.exists("%s (%d)%s" % (base, i, ext)):
        i += 1
    return "%s (%d)%s" % (base, i, ext)


def _targets(sources, dest):
    if isinstance(sources, str):
        sources = [sources]
    raw = (dest or "").strip().strip('"')
    dest = P(dest)                               # normpath drops a trailing slash: read it from the raw text
    into = len(sources) > 1 or os.path.isdir(dest) or raw.endswith(("\\", "/"))
    return [(P(s), os.path.join(dest, os.path.basename(P(s).rstrip("\\"))) if into else dest) for s in sources]


def _same(a, b):
    return _norm(a) == _norm(b)


def _resolve_conflict(dst, overwrite, src=None):
    if not os.path.exists(dst):
        return dst
    if src is not None and _same(src, dst):
        return dst                               # case-only rename of the same item
    if overwrite in (None, ""):
        overwrite = "error"
    if overwrite == "skip":
        return None
    if overwrite == "rename":
        return _unique(dst)
    if overwrite == "overwrite":
        return dst
    raise ToolError("destination exists: %s (overwrite: skip|overwrite|rename)" % dst)


def copy(sources, dest, overwrite="error", preserve=True, dry_run=False):
    out = []
    for src, dst in _targets(sources, dest):
        if not os.path.exists(src):
            out.append({"source": src, "error": "not found"})
            continue
        if _same(src, dst):
            out.append({"source": src, "error": "source and destination are the same"})
            continue
        if os.path.isdir(src) and _norm(dst).startswith(_norm(src) + "\\"):
            out.append({"source": src, "error": "cannot copy a folder into itself"})
            continue
        d2 = _resolve_conflict(dst, overwrite)
        if d2 is None:
            out.append({"source": src, "skipped": "exists", "dest": dst})
            continue
        if not dry_run:
            if os.path.isdir(src):
                if os.path.exists(d2):
                    guard(d2, "overwrite")
                shutil.copytree(src, d2, symlinks=True, dirs_exist_ok=overwrite == "overwrite",
                                copy_function=shutil.copy2 if preserve else shutil.copy)
            else:
                if os.path.exists(d2):
                    guard(d2, "overwrite")
                os.makedirs(os.path.dirname(d2), exist_ok=True)
                (shutil.copy2 if preserve else shutil.copy)(src, d2)
        out.append({"source": src, "dest": d2})
    return {"dry_run": dry_run, "results": out}


def move(sources, dest, overwrite="error", dry_run=False):
    out = []
    for src, dst in _targets(sources, dest):
        if not os.path.lexists(src):
            out.append({"source": src, "error": "not found"})
            continue
        guard(src, "move")
        if os.path.isdir(src) and _norm(dst).startswith(_norm(src) + "\\"):
            out.append({"source": src, "error": "cannot move a folder into itself"})
            continue
        if src == dst:
            out.append({"source": src, "skipped": "same path", "dest": dst})
            continue
        d2 = _resolve_conflict(dst, overwrite, src)
        if d2 is None:
            out.append({"source": src, "skipped": "exists", "dest": dst})
            continue
        if not dry_run:
            if _same(d2, src):                   # case-only rename: go through a temporary name
                tmp = _unique(src + ".ntfsmcp-rename")
                os.rename(src, tmp)
                os.rename(tmp, d2)
                out.append({"source": src, "dest": d2})
                continue
            if os.path.exists(d2) and overwrite == "overwrite":
                guard(d2, "overwrite")
                if os.path.isdir(d2) and not os.path.islink(d2):
                    shutil.rmtree(d2)
                else:
                    os.remove(d2)
            os.makedirs(os.path.dirname(d2), exist_ok=True)
            shutil.move(src, d2)
        out.append({"source": src, "dest": d2})
    return {"dry_run": dry_run, "results": out}


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wt.BOOL), ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wt.LPCWSTR)]


def recycle(paths):
    sh = ctypes.WinDLL("shell32")
    op = SHFILEOPSTRUCTW()
    op.wFunc = 3            # FO_DELETE
    op.pFrom = "\0".join(paths) + "\0\0"
    op.fFlags = 0x40 | 0x10 | 0x4 | 0x400   # ALLOWUNDO NOCONFIRMATION SILENT NOERRORUI
    rc = sh.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        raise ToolError("recycle failed (code %d)" % rc)
    return not op.fAnyOperationsAborted


def delete(paths, permanent=False, dry_run=False):
    ps = [P(x) for x in paths]
    found, missing = [], []
    for p in ps:
        (found if os.path.lexists(p) else missing).append(p)
    for p in found:
        guard(p, "delete")
        if not permanent and W.GetDriveTypeW(os.path.splitdrive(p)[0] + "\\") != W.DRIVE_FIXED:
            raise ToolError("%s is not on a fixed drive, so it has no Recycle Bin; pass permanent=true to delete it for good" % p)
    if dry_run:
        return {"dry_run": True, "would_delete": found, "missing": missing, "permanent": permanent}
    if not permanent:
        if found:
            recycle(found)
        return {"recycled": found, "missing": missing}
    done = []
    def onerr(fn, path, _e):
        os.chmod(path, _stat.S_IWRITE)
        fn(path)
    for p in found:
        if os.path.isdir(p) and not os.path.islink(p) and not _is_junction(p):
            try:
                shutil.rmtree(p, onexc=onerr)        # Python 3.12+
            except TypeError:
                shutil.rmtree(p, onerror=onerr)
        elif os.path.isdir(p):
            os.rmdir(p)                              # a junction / folder symlink: remove the link, not the target
        else:
            try:
                os.remove(p)
            except PermissionError:
                os.chmod(p, _stat.S_IWRITE)
                os.remove(p)
        done.append(p)
    return {"deleted_permanently": done, "missing": missing}


def _is_junction(p):
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def make_dir(paths):
    out = []
    for raw in paths:
        p = P(raw)
        existed = os.path.isdir(p)
        os.makedirs(p, exist_ok=True)
        out.append({"path": p, "created": not existed})
    return {"results": out}


# ---- batch over a list -------------------------------------------------------------------------
def rename_plan(paths, pattern, replacement, regex=True, case=False):
    plan = []
    for i, raw in enumerate(paths, 1):
        p = P(raw)
        d, name = os.path.split(p.rstrip("\\"))
        if regex:
            new = re.sub(pattern, replacement, name, flags=0 if case else re.I)
        else:
            new = name.replace(pattern, replacement) if case else re.sub(re.escape(pattern), lambda m: replacement, name, flags=re.I)
        if "{n" in new:
            new = re.sub(r"\{n(?::(\d+))?\}", lambda m: str(i).zfill(int(m.group(1) or 0)), new)
        if new != name:
            plan.append((p, os.path.join(d, new)))
    return plan


def rename(plan, overwrite="error", dry_run=True):
    out = []
    targets = set()
    for src, dst in plan:
        guard(src, "rename")
        key = _norm(dst)
        if key in targets:
            out.append({"source": src, "dest": dst, "error": "two files would get this name"})
            continue
        targets.add(key)
        if os.path.exists(dst) and _norm(dst) != _norm(src):
            d2 = _resolve_conflict(dst, overwrite) if overwrite != "error" else None
            if d2 is None:
                out.append({"source": src, "dest": dst, "error" if overwrite == "error" else "skipped": "exists"})
                continue
            dst = d2
        if not dry_run:
            if _same(src, dst):                  # case-only rename
                tmp = _unique(src + ".ntfsmcp-rename")
                os.rename(src, tmp)
                os.rename(tmp, dst)
            elif overwrite == "overwrite":
                os.replace(src, dst)
            else:
                os.rename(src, dst)
        out.append({"source": src, "dest": dst})
    return {"dry_run": dry_run, "count": len(out), "results": out}


# ---- content search / replace -------------------------------------------------------------------
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "$recycle.bin", "system volume information",
             ".hg", ".svn", ".tox", ".mypy_cache", ".pytest_cache", "dist", "build", ".next", "target"}


def walk_files(roots, include=(), exclude=(), skip_dirs=True):
    for root in roots:
        if os.path.isfile(root):
            yield root
            continue
        for d, dirs, files in os.walk(root):
            if skip_dirs:
                dirs[:] = [x for x in dirs if x.lower() not in SKIP_DIRS]
            for f in files:
                if include and not any(fnmatch.fnmatch(f.lower(), g.lower()) for g in include):
                    continue
                if exclude and any(fnmatch.fnmatch(f.lower(), g.lower()) for g in exclude):
                    continue
                yield os.path.join(d, f)


def _compile(pattern, regex, case, word, multiline):
    pat = pattern if regex else re.escape(pattern)
    if word:
        pat = r"(?<!\w)(?:%s)(?!\w)" % pat
    flags = (0 if case else re.I) | (re.M if multiline else 0) | (re.S if multiline else 0)
    try:
        return re.compile(pat, flags)
    except re.error as e:
        raise ToolError("bad pattern: %s" % e)


def grep(files, pattern, regex=True, case=False, word=False, multiline=False, context=0, output="lines",
         max_results=500, max_size=20 << 20, threads=12):
    rx = _compile(pattern, regex, case, word, multiline)
    results, counts = [], []
    state = {"n": 0, "files": 0, "skipped": 0}

    def scan(path):
        if state["n"] >= max_results:
            return None
        try:
            if os.path.getsize(path) > max_size:
                state["skipped"] += 1
                return None
            with open(path, "rb") as f:
                b = f.read()
        except OSError:
            state["skipped"] += 1
            return None
        if is_binary(b):
            return None
        text = decode(b)[0]
        if output == "files":
            return (path, None) if rx.search(text) else None
        if multiline:
            hits = []
            for m in rx.finditer(text):
                ln = text.count("\n", 0, m.start()) + 1
                hits.append({"line": ln, "match": m.group(0)[:500]})
                if len(hits) >= 200:
                    break
            return (path, hits) if hits else None
        lines = text.splitlines()
        hits = []
        for i, line in enumerate(lines):
            if rx.search(line):
                h = {"line": i + 1, "text": line[:500]}
                if context:
                    h["before"] = [x[:300] for x in lines[max(0, i - context):i]]
                    h["after"] = [x[:300] for x in lines[i + 1:i + 1 + context]]
                hits.append(h)
        return (path, hits) if hits else None

    with ThreadPoolExecutor(threads) as ex:
        for r in ex.map(scan, files):
            state["files"] += 1
            if not r:
                continue
            path, hits = r
            if output == "files":
                results.append(path)
                state["n"] += 1
            elif output == "count":
                counts.append({"path": path, "matches": len(hits)})
                state["n"] += 1
            else:
                for h in hits:
                    if state["n"] >= max_results:
                        break
                    h["path"] = path
                    results.append(h)
                    state["n"] += 1
            if state["n"] >= max_results:
                break
    out = {"files_scanned": state["files"], "skipped_large_or_unreadable": state["skipped"],
           "truncated": state["n"] >= max_results}
    if output == "count":
        out["results"] = counts
    else:
        out["results"] = results
    return out


def replace_in_files(files, pattern, replacement, regex=True, case=False, word=False, dry_run=True, max_files=2000,
                     max_size=20 << 20):
    rx = _compile(pattern, regex, case, word, False)
    out = []
    total = 0
    for path in files:
        if len(out) >= max_files:
            break
        try:
            if os.path.getsize(path) > max_size:
                continue
            with open(path, "rb") as f:
                b = f.read()
        except OSError:
            continue
        if is_binary(b):
            continue
        text, enc, bom = decode(b)
        new, n = rx.subn(replacement if regex else replacement.replace("\\", "\\\\"), text)
        if not n:
            continue
        guard(path, "edit")
        total += n
        rec = {"path": path, "replacements": n}
        if dry_run and len(out) < 20:
            rec["diff"] = _diff(text, new, path, 1, 2000)
        if not dry_run:
            write_bytes(path, encode(new, enc, bom), False)
        out.append(rec)
    return {"dry_run": dry_run, "files_changed": len(out), "replacements": total, "results": out}


# ---- hash / compare -----------------------------------------------------------------------------
def hash_file(path, algos=("sha256",), limit=None):
    hs = {}
    crc = None
    for a in algos:
        if a == "crc32":
            crc = 0
        else:
            hs[a] = hashlib.new(a)
    left = limit
    with open(path, "rb") as f:
        while True:
            n = 1 << 20 if left is None else min(1 << 20, left)
            if n <= 0:
                break
            b = f.read(n)
            if not b:
                break
            if left is not None:
                left -= len(b)
            for h in hs.values():
                h.update(b)
            if crc is not None:
                crc = zlib.crc32(b, crc)
    out = {a: h.hexdigest() for a, h in hs.items()}
    if crc is not None:
        out["crc32"] = "%08x" % crc
    return out


def hash_files(paths, algorithms=("sha256",)):
    for a in algorithms:
        if a != "crc32" and a not in hashlib.algorithms_available:
            raise ToolError("unknown algorithm %s" % a)
    out = []
    for raw in paths:
        p = P(raw)
        try:
            out.append(dict(path=p, size=os.path.getsize(p), **hash_file(p, algorithms)))
        except OSError as e:
            out.append({"path": p, "error": str(e)})
    return {"results": out}


def compare(left, right, context=3, shallow=False, max_list=200):
    a, b = P(left), P(right)
    if os.path.isdir(a) and os.path.isdir(b):
        only_l, only_r, diff, errs = [], [], [], []

        def rec(dc, rel):
            only_l.extend(os.path.join(rel, x) for x in dc.left_only)
            only_r.extend(os.path.join(rel, x) for x in dc.right_only)
            if not shallow:
                _m, mism, er = filecmp.cmpfiles(dc.left, dc.right, dc.common_files, shallow=False)
                diff.extend(os.path.join(rel, x) for x in mism)
                errs.extend(os.path.join(rel, x) for x in er)
            else:
                diff.extend(os.path.join(rel, x) for x in dc.diff_files)
            for name, sub in dc.subdirs.items():
                rec(sub, os.path.join(rel, name))
        rec(filecmp.dircmp(a, b), "")
        return {"left": a, "right": b, "identical": not (only_l or only_r or diff),
                "only_left": only_l[:max_list], "only_right": only_r[:max_list], "different": diff[:max_list],
                "errors": errs[:max_list], "counts": {"only_left": len(only_l), "only_right": len(only_r), "different": len(diff)}}
    if not (os.path.isfile(a) and os.path.isfile(b)):
        raise ToolError("compare two files or two folders")
    sa, sb = os.path.getsize(a), os.path.getsize(b)
    with open(a, "rb") as fa, open(b, "rb") as fb:
        ha, hb = fa.read(8192), fb.read(8192)
    if not is_binary(ha) and not is_binary(hb) and sa < 20 << 20 and sb < 20 << 20:
        ta, tb = read_text(a)[0], read_text(b)[0]
        if ta == tb:
            return {"identical": True, "left": a, "right": b}
        d = "".join(difflib.unified_diff(ta.splitlines(True), tb.splitlines(True), a, b, n=context))
        return {"identical": False, "left": a, "right": b, "diff": d[:60000], "truncated": len(d) > 60000}
    if sa == sb and filecmp.cmp(a, b, shallow=False):
        return {"identical": True, "left": a, "right": b}
    off = 0
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(1 << 16), fb.read(1 << 16)
            if x != y:
                for i in range(min(len(x), len(y))):
                    if x[i] != y[i]:
                        off += i
                        break
                else:
                    off += min(len(x), len(y))
                break
            if not x:
                break
            off += len(x)
    return {"identical": False, "binary": True, "left_size": sa, "right_size": sb, "first_difference_at": off}


# ---- archives -----------------------------------------------------------------------------------
def _safe_member(dest, name):
    target = os.path.normpath(os.path.join(dest, name))
    if _norm(target) != _norm(dest) and not _norm(target).startswith(_norm(dest) + "\\"):
        raise ToolError("unsafe path in archive: %s" % name)
    return target


def archive(action, archive_path, sources=None, dest=None, fmt=None, members=None, level=6, overwrite=False):
    ap = P(archive_path)
    fmt = fmt or ("zip" if ap.lower().endswith(".zip") else "tar.gz" if ap.lower().endswith((".tar.gz", ".tgz"))
                  else "tar.bz2" if ap.lower().endswith(".tar.bz2") else "tar.xz" if ap.lower().endswith(".tar.xz")
                  else "tar" if ap.lower().endswith(".tar") else "zip")
    if action == "create":
        if os.path.exists(ap) and not overwrite:
            raise ToolError("archive exists: %s (overwrite=true to replace)" % ap)
        srcs = [P(s) for s in sources or []]
        if not srcs:
            raise ToolError("sources required")
        n = 0
        if fmt == "zip":
            with zipfile.ZipFile(ap, "w", zipfile.ZIP_DEFLATED, compresslevel=level) as z:
                for s in srcs:
                    base = os.path.dirname(s.rstrip("\\"))
                    for f in walk_files([s], skip_dirs=False):
                        z.write(f, os.path.relpath(f, base))
                        n += 1
        else:
            mode = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}[fmt]
            with tarfile.open(ap, mode) as t:
                for s in srcs:
                    t.add(s, arcname=os.path.basename(s.rstrip("\\")))
                    n += 1
        return {"archive": ap, "format": fmt, "entries_added": n, "size": os.path.getsize(ap)}
    if action == "list":
        if zipfile.is_zipfile(ap):
            with zipfile.ZipFile(ap) as z:
                items = [{"name": i.filename, "size": i.file_size, "compressed": i.compress_size} for i in z.infolist()]
        else:
            with tarfile.open(ap) as t:
                items = [{"name": m.name, "size": m.size, "type": "dir" if m.isdir() else "file"} for m in t.getmembers()]
        return {"archive": ap, "count": len(items), "entries": items[:5000]}
    if action == "extract":
        d = P(dest or os.path.splitext(ap)[0])
        os.makedirs(d, exist_ok=True)
        n = 0
        if zipfile.is_zipfile(ap):
            with zipfile.ZipFile(ap) as z:
                for i in z.infolist():
                    if members and i.filename not in members:
                        continue
                    t = _safe_member(d, i.filename)
                    if os.path.exists(t) and not overwrite and not i.is_dir():
                        continue
                    z.extract(i, d)
                    n += 1
        else:
            with tarfile.open(ap) as t:
                ms = [m for m in t.getmembers() if not members or m.name in members]
                for m in ms:
                    _safe_member(d, m.name)
                    if m.issym() or m.islnk():
                        _safe_member(d, os.path.join(os.path.dirname(m.name), m.linkname))
                try:
                    t.extractall(d, members=ms, filter="data")
                except TypeError:                    # Python without extraction filters
                    t.extractall(d, members=ms)
                n = len(ms)
        return {"archive": ap, "dest": d, "extracted": n}
    raise ToolError("action: create|list|extract")


# ---- links / attributes / streams / ACL / locks --------------------------------------------------
def _ps(script, **env):
    e = dict(os.environ)
    e.update({"NTFSMCP_" + k.upper(): str(v) for k, v in env.items()})
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                       text=True, env=e, timeout=60)
    if r.returncode != 0:
        raise ToolError(r.stderr.strip() or "powershell failed")
    return r.stdout.strip()


def link(action, path, target=None, arguments=None, workdir=None, description=None):
    p = P(path)
    if action == "read":
        if p.lower().endswith(".lnk"):
            out = _ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:NTFSMCP_P); "
                      "@{target=$s.TargetPath;arguments=$s.Arguments;workdir=$s.WorkingDirectory;description=$s.Description} | ConvertTo-Json -Compress", p=p)
            import json
            return dict(path=p, kind="shortcut", **json.loads(out))
        st = os.lstat(p)
        a = getattr(st, "st_file_attributes", 0)
        if a & 0x400:
            return {"path": p, "kind": "junction" if getattr(st, "st_reparse_tag", 0) == 0xA0000003 else "symlink",
                    "target": os.readlink(p)}
        return {"path": p, "kind": "hardlink" if st.st_nlink > 1 else "none", "links": st.st_nlink}
    t = P(target) if target else None
    if not t:
        raise ToolError("target required")
    if os.path.lexists(p):
        raise ToolError("exists: %s" % p)
    if action == "hardlink":
        os.link(t, p)
    elif action == "symlink":
        try:
            os.symlink(t, p, target_is_directory=os.path.isdir(t))
        except OSError as e:
            raise ToolError("symlink failed (%s). Developer Mode or admin rights are needed; a junction works for folders." % e)
    elif action == "junction":
        if not os.path.isdir(t):
            raise ToolError("junction target must be a folder")
        try:
            import _winapi
            _winapi.CreateJunction(t, p)
        except (ImportError, AttributeError):
            r = subprocess.run(["cmd", "/c", "mklink", "/J", p, t], capture_output=True, text=True)
            if r.returncode:
                raise ToolError(r.stderr.strip() or r.stdout.strip())
    elif action == "shortcut":
        if not p.lower().endswith(".lnk"):
            p += ".lnk"
        _ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:NTFSMCP_P); $s.TargetPath=$env:NTFSMCP_T; "
            "if($env:NTFSMCP_A){$s.Arguments=$env:NTFSMCP_A}; if($env:NTFSMCP_W){$s.WorkingDirectory=$env:NTFSMCP_W}; "
            "if($env:NTFSMCP_D){$s.Description=$env:NTFSMCP_D}; $s.Save()", p=p, t=t, a=arguments or "", w=workdir or "",
            d=description or "")
    else:
        raise ToolError("action: read|hardlink|symlink|junction|shortcut")
    return {"created": p, "kind": action, "target": t}


def _set_ctime(path, ts):
    ft = int(ts * 10_000_000) + 116444736000000000
    h = W.CreateFileW(path, W.FILE_WRITE_ATTRIBUTES, W.FILE_SHARE_ALL, None, W.OPEN_EXISTING, W.FILE_FLAG_BACKUP_SEMANTICS, None)
    if h is None or h == W.INVALID_HANDLE_VALUE:
        raise W.err()
    try:
        v = ctypes.c_longlong(ft)
        if not SetFileTime(h, ctypes.byref(v), None, None):
            raise W.err()
    finally:
        W.CloseHandle(h)


def set_attributes(paths, readonly=None, hidden=None, system=None, archive=None, not_indexed=None, temporary=None,
                   modified=None, created=None, accessed=None, compress=None, unblock=False):
    out = []
    flags = {"readonly": readonly, "hidden": hidden, "system": system, "archive": archive, "not_indexed": not_indexed,
             "temporary": temporary}
    for raw in paths:
        p = P(raw)
        guard(p, "change")
        a = GetFileAttributesW(p)
        if a == 0xFFFFFFFF:
            out.append({"path": p, "error": "not found"})
            continue
        na = a
        for k, val in flags.items():
            if val is True:
                na |= ATTR[k]
            elif val is False:
                na &= ~ATTR[k]
        if na != a:
            if not SetFileAttributesW(p, na & 0x2127 or 0x80):
                raise W.err()
        mt, at, ct = parse_time(modified), parse_time(accessed), parse_time(created)
        if mt is not None or at is not None:
            st = os.stat(p)
            os.utime(p, (at if at is not None else st.st_atime, mt if mt is not None else st.st_mtime))
        if ct is not None:
            _set_ctime(p, ct)
        if compress is not None:
            r = subprocess.run(["compact", "/c" if compress else "/u", "/i", "/q"] + (["/s:" + p] if os.path.isdir(p) else [p]),
                               capture_output=True, text=True)
            if r.returncode:
                raise ToolError(r.stdout.strip() or r.stderr.strip())
        if unblock:
            try:
                os.remove(p + ":Zone.Identifier")
            except OSError:
                pass
        out.append({"path": p, "attrs": attr_letters(GetFileAttributesW(p))})
    return {"results": out}


def streams(action, path, name=None, content=None, is_base64=False):
    p = P(path)
    if action == "list":
        return {"path": p, "streams": streams_of(p)}
    if not name or ":" in name or "\\" in name:
        raise ToolError("stream name required (no ':' or '\\')")
    sp = p + ":" + name
    if action == "read":
        with open(sp, "rb") as f:
            b = f.read(4 << 20)
        if is_binary(b):
            return {"path": sp, "size": len(b), "base64": base64.b64encode(b).decode()}
        return {"path": sp, "size": len(b), "content": decode(b)[0]}
    guard(p, "change streams of")
    if action == "write":
        data = base64.b64decode(content or "") if is_base64 else (content or "").encode("utf-8")
        with open(sp, "wb") as f:
            f.write(data)
        return {"path": sp, "bytes_written": len(data)}
    if action == "delete":
        os.remove(sp)
        return {"deleted": sp}
    raise ToolError("action: list|read|write|delete")


RIGHTS = re.compile(r"^(?:F|M|RX|R|W|D|\((?:[A-Z]+,?)+\))+$")


def permissions(action, path, principal=None, rights=None, inherit=True, recursive=False):
    p = P(path)
    if action == "view":
        r = subprocess.run(["icacls", p], capture_output=True, text=True)
        return {"path": p, "owner": _owner(p), "acl": r.stdout.strip() or r.stderr.strip()}
    guard(p, "change permissions of")
    args = ["icacls", p]
    if action in ("grant", "deny"):
        if not principal or not rights or not RIGHTS.match(rights.upper()):
            raise ToolError("principal and rights (F, M, RX, R, W, D or (..) list) required")
        spec = ("(OI)(CI)" if inherit and os.path.isdir(p) else "") + rights.upper()
        args += ["/grant:r" if action == "grant" else "/deny", "%s:%s" % (principal, spec)]
    elif action == "remove":
        if not principal:
            raise ToolError("principal required")
        args += ["/remove", principal]
    elif action == "reset":
        args += ["/reset"]
    elif action == "set_owner":
        if not principal:
            raise ToolError("principal required")
        args += ["/setowner", principal]
    else:
        raise ToolError("action: view|grant|deny|remove|reset|set_owner")
    if recursive:
        args += ["/T"]
    args += ["/C", "/Q"]
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode:
        raise ToolError(r.stdout.strip() + " " + r.stderr.strip())
    return {"path": p, "action": action, "result": r.stdout.strip()}


class RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", wt.DWORD), ("ProcessStartTime", wt.FILETIME)]


class RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [("Process", RM_UNIQUE_PROCESS), ("strAppName", ctypes.c_wchar * 256),
                ("strServiceShortName", ctypes.c_wchar * 64), ("ApplicationType", ctypes.c_int),
                ("AppStatus", wt.ULONG), ("TSSessionId", wt.DWORD), ("bRestartable", wt.BOOL)]


def locks(paths):
    rm = ctypes.WinDLL("rstrtmgr")
    sess = wt.DWORD(0)
    key = ctypes.create_unicode_buffer(33)
    if rm.RmStartSession(ctypes.byref(sess), 0, key):
        raise ToolError("RmStartSession failed")
    try:
        ps = [P(x) for x in paths]
        arr = (wt.LPCWSTR * len(ps))(*ps)
        if rm.RmRegisterResources(sess, len(ps), arr, 0, None, 0, None):
            raise ToolError("RmRegisterResources failed")
        needed, count, reasons = wt.UINT(0), wt.UINT(0), wt.DWORD(0)
        rc = rm.RmGetList(sess, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        procs = []
        if rc == 234 and needed.value:
            info = (RM_PROCESS_INFO * needed.value)()
            count = wt.UINT(needed.value)
            rc = rm.RmGetList(sess, ctypes.byref(needed), ctypes.byref(count), info, ctypes.byref(reasons))
            if rc == 0:
                for i in range(count.value):
                    x = info[i]
                    procs.append({"pid": x.Process.dwProcessId, "app": x.strAppName,
                                  "service": x.strServiceShortName or None})
        elif rc not in (0,):
            raise ToolError("RmGetList failed (%d)" % rc)
        return {"paths": ps, "locked_by": procs}
    finally:
        rm.RmEndSession(sess)


def open_path(path, action="open"):
    p = P(path)
    if not os.path.exists(p):
        raise ToolError("not found: %s" % p)
    if action == "open":
        os.startfile(p)
    elif action == "reveal":
        subprocess.Popen(["explorer", "/select,", p])
    elif action == "properties":
        os.startfile(p, "properties")
    elif action == "edit":
        os.startfile(p, "edit")
    else:
        raise ToolError("action: open|reveal|properties|edit")
    return {"path": p, "action": action}


def disk_info():
    out = []
    mask = W.GetLogicalDrives()
    kinds = {2: "removable", 3: "fixed", 4: "network", 5: "cdrom", 6: "ramdisk"}
    for i in range(26):
        if mask & (1 << i):
            root = chr(65 + i) + ":\\"
            fs, label, serial = W.volume_fs(root)
            total, free = W.disk_space(root)
            out.append({"drive": root, "type": kinds.get(W.GetDriveTypeW(root), "unknown"), "fs": fs, "label": label,
                        "serial": ("%08X" % serial) if serial else None, "total": total, "free": free,
                        "total_h": human(total) if total else None, "free_h": human(free) if free else None})
    return {"volumes": out}
