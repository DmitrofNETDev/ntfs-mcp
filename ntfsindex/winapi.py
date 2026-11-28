"""Thin ctypes layer over the Win32 calls the indexer needs. Standard library only."""
import ctypes
import struct
from ctypes import wintypes as wt

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)

HANDLE = wt.HANDLE
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_ALL = 7
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_READ_ATTRIBUTES = 0x80
FILE_WRITE_ATTRIBUTES = 0x100

FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_CREATE_USN_JOURNAL = 0x000900E7
FSCTL_READ_USN_JOURNAL = 0x000900BB
FSCTL_ENUM_USN_DATA = 0x000900B3

ERROR_HANDLE_EOF = 38
ERROR_MORE_DATA = 234
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_BUSY = 231
ERROR_JOURNAL_DELETE_IN_PROGRESS = 1178
ERROR_JOURNAL_NOT_ACTIVE = 1179
ERROR_JOURNAL_ENTRY_DELETED = 1181

DRIVE_FIXED = 3


def _fn(lib, name, res, *args):
    f = getattr(lib, name)
    f.restype = res
    f.argtypes = args
    return f


LPVOID = ctypes.c_void_p
PDWORD = ctypes.POINTER(wt.DWORD)

CreateFileW = _fn(k32, "CreateFileW", HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, LPVOID, wt.DWORD, wt.DWORD, HANDLE)
CloseHandle = _fn(k32, "CloseHandle", wt.BOOL, HANDLE)
DeviceIoControl = _fn(k32, "DeviceIoControl", wt.BOOL, HANDLE, wt.DWORD, LPVOID, wt.DWORD, LPVOID, wt.DWORD, PDWORD, LPVOID)
ReadFile = _fn(k32, "ReadFile", wt.BOOL, HANDLE, LPVOID, wt.DWORD, PDWORD, LPVOID)
WriteFile = _fn(k32, "WriteFile", wt.BOOL, HANDLE, LPVOID, wt.DWORD, PDWORD, LPVOID)
SetFilePointerEx = _fn(k32, "SetFilePointerEx", wt.BOOL, HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wt.DWORD)
GetLogicalDrives = _fn(k32, "GetLogicalDrives", wt.DWORD)
GetDriveTypeW = _fn(k32, "GetDriveTypeW", wt.UINT, wt.LPCWSTR)
GetVolumeInformationW = _fn(k32, "GetVolumeInformationW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, wt.DWORD, PDWORD, PDWORD, PDWORD, wt.LPWSTR, wt.DWORD)
GetDiskFreeSpaceExW = _fn(k32, "GetDiskFreeSpaceExW", wt.BOOL, wt.LPCWSTR, ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong))
GetFileInformationByHandleEx = _fn(k32, "GetFileInformationByHandleEx", wt.BOOL, HANDLE, ctypes.c_int, LPVOID, wt.DWORD)
GetCurrentProcess = _fn(k32, "GetCurrentProcess", HANDLE)


class FILE_ID_DESCRIPTOR(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("Type", ctypes.c_int), ("FileId", ctypes.c_longlong), ("_pad", ctypes.c_longlong)]


OpenFileById = _fn(k32, "OpenFileById", HANDLE, HANDLE, ctypes.POINTER(FILE_ID_DESCRIPTOR), wt.DWORD, wt.DWORD, LPVOID, wt.DWORD)


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


GetProcessMemoryInfo = _fn(psapi, "GetProcessMemoryInfo", wt.BOOL, HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wt.DWORD)


def err():
    return ctypes.WinError(ctypes.get_last_error())


def _check_handle(h):
    if h is None or h == INVALID_HANDLE_VALUE:
        raise err()
    return h


def open_volume(letter):
    """Handle to the raw volume (needs administrator rights)."""
    return _check_handle(CreateFileW("\\\\.\\%s:" % letter, GENERIC_READ, FILE_SHARE_ALL, None, OPEN_EXISTING, 0, None))


def open_dir(path):
    return _check_handle(CreateFileW(path, FILE_READ_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None))


def close(h):
    if h:
        CloseHandle(h)


def ioctl(h, code, inbuf=None, outsize=0, outbuf=None):
    if outbuf is None and outsize:
        outbuf = ctypes.create_string_buffer(outsize)
    n = wt.DWORD(0)
    ok = DeviceIoControl(h, code, inbuf, len(inbuf) if inbuf else 0, outbuf, outsize, ctypes.byref(n), None)
    if not ok:
        raise err()
    return ctypes.string_at(outbuf, n.value) if outbuf is not None else b""


def read_at(h, offset, size):
    """Read `size` bytes at a sector-aligned offset of a raw volume, as a mutable bytearray."""
    if not SetFilePointerEx(h, offset, None, 0):
        raise err()
    buf = ctypes.create_string_buffer(size)
    n = wt.DWORD(0)
    if not ReadFile(h, buf, size, ctypes.byref(n), None):
        raise err()
    return bytearray(ctypes.string_at(buf, n.value))


_BASIC = struct.Struct("<qqqqI")
_STD = struct.Struct("<qqIBB")


def info_by_id(hint, frn):
    """(ctime, mtime, attributes, size, is_dir) of a file by its file reference number, or None."""
    if frn >= 1 << 63:
        frn -= 1 << 64
    d = FILE_ID_DESCRIPTOR(24, 0, frn, 0)
    h = OpenFileById(hint, ctypes.byref(d), FILE_READ_ATTRIBUTES, FILE_SHARE_ALL, None, FILE_FLAG_BACKUP_SEMANTICS)
    if h is None or h == INVALID_HANDLE_VALUE:
        return None
    try:
        b = ctypes.create_string_buffer(40)
        s = ctypes.create_string_buffer(24)
        if not GetFileInformationByHandleEx(h, 0, b, 40) or not GetFileInformationByHandleEx(h, 1, s, 24):
            return None
        ct, _at, mt, _cht, fa = _BASIC.unpack_from(b.raw)
        _alloc, eof, _links, _dp, isdir = _STD.unpack_from(s.raw)
        return ct, mt, fa, eof, bool(isdir)
    finally:
        CloseHandle(h)


def volume_fs(root):
    fs = ctypes.create_unicode_buffer(64)
    label = ctypes.create_unicode_buffer(256)
    serial = wt.DWORD(0)
    if not GetVolumeInformationW(root, label, 256, ctypes.byref(serial), None, None, fs, 64):
        return None, None, None
    return fs.value, label.value, serial.value


def fixed_ntfs_volumes():
    mask = GetLogicalDrives()
    out = []
    for i in range(26):
        if mask & (1 << i):
            letter = chr(65 + i)
            root = letter + ":\\"
            if GetDriveTypeW(root) == DRIVE_FIXED and volume_fs(root)[0] == "NTFS":
                out.append(letter)
    return out


def disk_space(root):
    free, total, tfree = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    if not GetDiskFreeSpaceExW(root, ctypes.byref(free), ctypes.byref(total), ctypes.byref(tfree)):
        return None, None
    return total.value, tfree.value


def working_set():
    c = PROCESS_MEMORY_COUNTERS()
    c.cb = ctypes.sizeof(c)
    if GetProcessMemoryInfo(GetCurrentProcess(), ctypes.byref(c), c.cb):
        return c.WorkingSetSize
    return None
