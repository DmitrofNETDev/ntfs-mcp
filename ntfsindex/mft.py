"""Read a whole NTFS volume's Master File Table straight from the raw volume.

One sequential pass over $MFT gives, per file record: name, parent, attributes, size and
the created/modified times. Needs administrator rights (raw volume handle).
"""
import struct
from array import array

from . import winapi as W

MASK48 = (1 << 48) - 1
ROOT = 5
EXTEND = 11

HDR = struct.Struct("<4sHHQHHHHIIQ")      # FILE record header
ATT = struct.Struct("<IIBB")              # attribute type, length, non-resident, name length
U16 = struct.Struct("<H")
U32 = struct.Struct("<I")
U64 = struct.Struct("<Q")
SI = struct.Struct("<QQQQI")              # $STANDARD_INFORMATION: ctime, mtime, mft-mtime, atime, attributes
VOLDATA = struct.Struct("<qqqqqIIIIqqqqq")  # NTFS_VOLUME_DATA_BUFFER
ALIST = struct.Struct("<IHBBQQH")         # $ATTRIBUTE_LIST entry


class MftError(Exception):
    pass


def volume_data(h):
    raw = W.ioctl(h, W.FSCTL_GET_NTFS_VOLUME_DATA, None, 512)
    v = VOLDATA.unpack_from(raw)
    return {"serial": v[0] & 0xFFFFFFFFFFFFFFFF, "sector": v[5], "cluster": v[6], "rec": v[7],
            "mft_valid": v[9], "mft_lcn": v[10]}


def fixup(buf, off, rs):
    uo, uc = struct.unpack_from("<HH", buf, off + 4)
    u = off + uo
    for k in range(1, uc):
        p = off + (k << 9) - 2
        if p + 2 > off + rs:
            break
        buf[p:p + 2] = buf[u + 2 * k:u + 2 * k + 2]


def decode_runs(buf, pos, vcn):
    """Decode a non-resident attribute's run list: [(start_vcn, lcn or None, clusters)]."""
    runs = []
    lcn = 0
    while pos < len(buf):
        hdr = buf[pos]
        if hdr == 0:
            break
        ls, os_ = hdr & 0xF, hdr >> 4
        pos += 1
        length = int.from_bytes(buf[pos:pos + ls], "little")
        pos += ls
        if os_:
            lcn += int.from_bytes(buf[pos:pos + os_], "little", signed=True)
            pos += os_
            runs.append((vcn, lcn, length))
        else:
            runs.append((vcn, None, length))
        vcn += length
    return runs


def _attrs(buf, off, rs):
    aoff = U16.unpack_from(buf, off + 20)[0]
    used = U32.unpack_from(buf, off + 24)[0]
    a = off + aoff
    end = off + min(used, rs)
    while a + 16 <= end:
        t, alen, nonres, nlen = ATT.unpack_from(buf, a)
        if t == 0xFFFFFFFF or alen < 16:
            break
        yield t, a, alen, nonres, nlen
        a += alen


def _data_runs(buf, off, rs):
    runs, alist = [], None
    for t, a, _alen, nonres, nlen in _attrs(buf, off, rs):
        if t == 0x20:
            alist = (a, nonres)
        elif t == 0x80 and nlen == 0 and nonres:
            svcn = U64.unpack_from(buf, a + 16)[0]
            roff = U16.unpack_from(buf, a + 32)[0]
            runs += decode_runs(buf, a + roff, svcn)
    return runs, alist


def _read_record(h, vd, runs, recno):
    rs, cs, sec = vd["rec"], vd["cluster"], max(vd["sector"], 512)
    byte = recno * rs
    vcn = byte // cs
    for v0, lcn, n in runs:
        if lcn is not None and v0 <= vcn < v0 + n:
            pos = (lcn + vcn - v0) * cs + byte % cs
            start = pos - pos % sec
            want = ((pos + rs - start + sec - 1) // sec) * sec
            b = W.read_at(h, start, want)
            rec = bytearray(b[pos - start:pos - start + rs])
            fixup(rec, 0, rs)
            return rec
    raise MftError("MFT record %d is outside the known $MFT runs" % recno)


def mft_runs(h, vd):
    rs, cs = vd["rec"], vd["cluster"]
    rec0 = W.read_at(h, vd["mft_lcn"] * cs, max(rs, vd["sector"]))[:rs]
    if rec0[:4] != b"FILE":
        raise MftError("record 0 is not a FILE record")
    fixup(rec0, 0, rs)
    runs, alist = _data_runs(rec0, 0, rs)
    if alist:
        a, nonres = alist
        if nonres:
            raise MftError("non-resident $ATTRIBUTE_LIST on $MFT is not supported")
        vlen = U32.unpack_from(rec0, a + 16)[0]
        p = a + U16.unpack_from(rec0, a + 20)[0]
        e = p + vlen
        ext = []
        while p + 26 <= e:
            et, elen, enl, _eno, _evcn, eref, _eid = ALIST.unpack_from(rec0, p)
            if elen == 0:
                break
            if et == 0x80 and enl == 0 and (eref & MASK48) != 0:
                ext.append(eref & MASK48)
            p += elen
        for r in dict.fromkeys(ext):
            more, _ = _data_runs(_read_record(h, vd, runs, r), 0, rs)
            runs += more
    runs = sorted(set(runs))
    if not runs:
        raise MftError("no $DATA runs for $MFT")
    return runs


def _parse_chunk(buf, n, rec0, rs, names, parent, seq, attr, size, mtime, ctime, xset):
    hdr = HDR.unpack_from
    att = ATT.unpack_from
    u16 = U16.unpack_from
    u32 = U32.unpack_from
    u64 = U64.unpack_from
    si = SI.unpack_from
    total = len(names)
    startswith = buf.startswith
    for i in range(n):
        off = i * rs
        if not startswith(b"FILE", off):
            continue
        _sig, uo, uc, _lsn, sq, _links, ao, fl, used, _alloc, base = hdr(buf, off)
        if not fl & 1:
            continue
        u = off + uo
        for k in range(1, uc):
            p = off + (k << 9) - 2
            buf[p:p + 2] = buf[u + 2 * k:u + 2 * k + 2]
        rec = rec0 + i
        base &= MASK48
        tgt = base if base else rec
        if tgt >= total:
            continue
        a = off + ao
        end = off + (used if used < rs else rs)
        nm = None
        pr = 0
        sz = -1
        while a + 16 <= end:
            t, alen, nr, nl = att(buf, a)
            if t == 0xFFFFFFFF or alen < 16:
                break
            if t == 0x30:
                if not nr and nm is None:
                    v = a + u16(buf, a + 20)[0]
                    if buf[v + 65] != 2:          # skip DOS 8.3 names
                        ln = buf[v + 64]
                        pr = u64(buf, v)[0] & MASK48
                        nm = buf[v + 66:v + 66 + 2 * ln].decode("utf-16-le", "surrogatepass")
            elif t == 0x10:
                if not nr and not base:
                    v = a + u16(buf, a + 20)[0]
                    ct, mt, _m, _at, fa = si(buf, v)
                    ctime[rec] = ct
                    mtime[rec] = mt
                    attr[rec] = fa
            elif t == 0x80:
                if nl == 0:
                    if nr:
                        if u64(buf, a + 16)[0] == 0:
                            sz = u64(buf, a + 48)[0]
                    else:
                        sz = u32(buf, a + 16)[0]
            a += alen
        if not base:
            seq[rec] = sq
            if fl & 2:
                attr[rec] |= 0x10
        if nm is not None and names[tgt] is None:
            if pr == EXTEND or pr in xset:
                xset.add(tgt)
            else:
                names[tgt] = nm
                parent[tgt] = pr
        if sz >= 0 and size[tgt] < 0:
            size[tgt] = sz


def scan(letter, chunk=4 << 20):
    """Full MFT pass for one volume. Returns the column data used by index.VolumeIndex."""
    h = W.open_volume(letter)
    try:
        vd = volume_data(h)
        rs, cs = vd["rec"], vd["cluster"]
        runs = mft_runs(h, vd)
        total = vd["mft_valid"] // rs
        names = [None] * total
        parent = array("Q", bytes(8 * total))
        seq = array("H", bytes(2 * total))
        attr = array("I", bytes(4 * total))
        size = array("q", [-1]) * total
        mtime = array("q", bytes(8 * total))
        ctime = array("q", bytes(8 * total))
        xset = {EXTEND}
        chunk = max(chunk - chunk % max(cs, rs), max(cs, rs))
        for vcn0, lcn, n in runs:
            if lcn is None:
                continue
            run_bytes = n * cs
            pos = 0
            while pos < run_bytes:
                rec_first = (vcn0 * cs + pos) // rs
                if rec_first >= total:
                    break
                want = min(chunk, run_bytes - pos, (total - rec_first) * rs)
                want -= want % rs
                if want <= 0:
                    break
                buf = W.read_at(h, lcn * cs + pos, want)
                _parse_chunk(buf, len(buf) // rs, rec_first, rs, names, parent, seq, attr, size, mtime, ctime, xset)
                pos += want
    finally:
        W.close(h)
    for r in range(min(16, total)):
        names[r] = None
    if total > ROOT:
        names[ROOT] = ""
        parent[ROOT] = ROOT
    # second pass for metadata trees under $Extend whose children came before their parents
    for s in list(xset):
        if s < total:
            names[s] = None
    return {"names": names, "parent": parent, "seq": seq, "attr": attr, "size": size,
            "mtime": mtime, "ctime": ctime, "root": ROOT, "serial": vd["serial"], "rec_size": rs}
