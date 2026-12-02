"""USN change journal: query, create, read, and full enumeration (fallback for the MFT reader)."""
import struct
from array import array

from . import winapi as W

MASK48 = (1 << 48) - 1
JDATA = struct.Struct("<QqqqqQQ")
READ_IN = struct.Struct("<qIIQQQ")
ENUM_IN = struct.Struct("<Qqq")
REC2 = struct.Struct("<IHHQQqqIIIIHH")
REC3_TAIL = struct.Struct("<qqIIIIHH")

R_DATA = 0x1 | 0x2 | 0x4
R_CREATE = 0x100
R_DELETE = 0x200
R_RENAME_OLD = 0x1000
R_RENAME_NEW = 0x2000
R_CLOSE = 0x80000000


def query(h):
    raw = W.ioctl(h, W.FSCTL_QUERY_USN_JOURNAL, None, 80)
    jid, first, nxt, lowest, mx, size, delta = JDATA.unpack_from(raw)
    return {"id": jid, "first": first, "next": nxt, "lowest": lowest, "max_size": size}


def ensure(h, create=True, max_size=64 << 20, delta=8 << 20):
    try:
        return query(h), False
    except OSError as e:
        if e.winerror != W.ERROR_JOURNAL_NOT_ACTIVE or not create:
            raise
    W.ioctl(h, W.FSCTL_CREATE_USN_JOURNAL, struct.pack("<QQ", max_size, delta), 0)
    return query(h), True


def parse(raw, pos=8):
    out = []
    n = len(raw)
    while pos + 60 <= n:
        rl, maj = struct.unpack_from("<IH", raw, pos)
        if rl < 8 or pos + rl > n:
            break
        if maj == 2:
            _rl, _maj, _mn, frn, pfrn, usn, ts, reason, _si, _sec, fa, nlen, noff = REC2.unpack_from(raw, pos)
        elif maj == 3:
            frn = struct.unpack_from("<Q", raw, pos + 8)[0]
            pfrn = struct.unpack_from("<Q", raw, pos + 24)[0]
            usn, ts, reason, _si, _sec, fa, nlen, noff = REC3_TAIL.unpack_from(raw, pos + 40)
        else:
            pos += rl
            continue
        name = raw[pos + noff:pos + noff + nlen].decode("utf-16-le", "surrogatepass")
        out.append((frn, pfrn, reason, fa, name, ts, usn))
        pos += rl
    return out


def read(h, start, jid, buf):
    """Changes from `start` on, without waiting. Returns (next_usn, records)."""
    raw = W.ioctl(h, W.FSCTL_READ_USN_JOURNAL, READ_IN.pack(start, 0xFFFFFFFF, 0, 0, 0, jid), len(buf), buf)
    if len(raw) < 8:
        return start, []
    return struct.unpack_from("<q", raw)[0], parse(raw, 8)


READ_IN_V1 = struct.Struct("<qIIQQQHH4x")     # READ_USN_JOURNAL_DATA_V1, padded to 48 bytes


def read_unprivileged(h, start, jid, buf):
    """Same as read() for a normal user: h is a handle to any folder on the volume; names come back empty."""
    raw = W.ioctl(h, W.FSCTL_READ_UNPRIVILEGED_USN_JOURNAL, READ_IN_V1.pack(start, 0xFFFFFFFF, 0, 0, 0, jid, 2, 3),
                  len(buf), buf)
    if len(raw) < 8:
        return start, []
    return struct.unpack_from("<q", raw)[0], parse(raw, 8)


def enum_scan(letter, total_hint, high_usn):
    """Names and parents of every file via FSCTL_ENUM_USN_DATA. No sizes or times (they stay unknown)."""
    from ctypes import create_string_buffer
    h = W.open_volume(letter)
    try:
        total = total_hint
        names = [None] * total
        parent = array("Q", bytes(8 * total))
        seq = array("H", bytes(2 * total))
        attr = array("I", bytes(4 * total))
        buf = create_string_buffer(1 << 20)
        start = 0
        while True:
            try:
                raw = W.ioctl(h, W.FSCTL_ENUM_USN_DATA, ENUM_IN.pack(start, 0, high_usn), len(buf), buf)
            except OSError as e:
                if e.winerror == W.ERROR_HANDLE_EOF:
                    break
                raise
            if len(raw) <= 8:
                break
            start = struct.unpack_from("<Q", raw)[0]
            for frn, pfrn, _reason, fa, name, _ts, _usn in parse(raw, 8):
                s = frn & MASK48
                if s >= total:
                    grow = s + 1 - total + 4096
                    names.extend([None] * grow)
                    parent.extend(array("Q", bytes(8 * grow)))
                    seq.extend(array("H", bytes(2 * grow)))
                    attr.extend(array("I", bytes(4 * grow)))
                    total += grow
                if (pfrn & MASK48) == 11:
                    continue
                names[s] = name
                parent[s] = pfrn & MASK48
                seq[s] = frn >> 48
                attr[s] = fa
    finally:
        W.close(h)
    for r in range(min(16, total)):
        names[r] = None
    names[5] = ""
    parent[5] = 5
    return {"names": names, "parent": parent, "seq": seq, "attr": attr,
            "size": array("q", [-1]) * total, "mtime": array("q", bytes(8 * total)),
            "ctime": array("q", bytes(8 * total)), "root": 5}
