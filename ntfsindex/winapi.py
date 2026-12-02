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

ERROR_ACCESS_DENIED = 5
ERROR_HANDLE_EOF = 38
ERROR_INVALID_PARAMETER = 87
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


# ---- no-admin access -------------------------------------------------------------------------------
# A normal user cannot open the raw volume, but can list folders with their file IDs
# (FileIdBothDirectoryInfo) and, on Windows 10 1709+, read the USN journal through a handle to any
# folder (FSCTL_READ_UNPRIVILEGED_USN_JOURNAL; records come without names).
FSCTL_READ_UNPRIVILEGED_USN_JOURNAL = 0x000903AB
FILE_LIST_DIRECTORY = 0x1
FileNameInfo = 2
FileIdBothDirectoryInfo = 10
FileIdBothDirectoryRestartInfo = 11
ERROR_NO_MORE_FILES = 18
ERROR_ALREADY_EXISTS = 183
_DIRINFO = struct.Struct("<IIqqqqqqIIIB")          # FILE_ID_BOTH_DIR_INFO up to ShortNameLength


def open_dir_list(path):
    return _check_handle(CreateFileW(path, FILE_LIST_DIRECTORY, FILE_SHARE_ALL, None, OPEN_EXISTING,
                                     FILE_FLAG_BACKUP_SEMANTICS, None))


def list_dir_ids(h, buf):
    """Entries of an open folder: [(name, file_id, attributes, size, ctime, mtime)] (no . and ..)."""
    out = []
    cls = FileIdBothDirectoryRestartInfo
    unpack = _DIRINFO.unpack_from
    while True:
        if not GetFileInformationByHandleEx(h, cls, buf, len(buf)):
            e = ctypes.get_last_error()
            if e in (ERROR_NO_MORE_FILES, ERROR_HANDLE_EOF):
                return out
            raise ctypes.WinError(e)
        cls = FileIdBothDirectoryInfo
        raw = buf.raw
        off = 0
        while True:
            nxt, _idx, ct, _at, mt, _cht, eof, _alloc, fa, nlen, _ea, _sl = unpack(raw, off)
            fid = int.from_bytes(raw[off + 96:off + 104], "little")
            name = raw[off + 104:off + 104 + nlen].decode("utf-16-le", "surrogatepass")
            if name != "." and name != "..":
                out.append((name, fid, fa, eof, ct, mt))
            if not nxt:
                break
            off += nxt


def name_by_id(hint, frn):
    """Volume-relative path (\\dir\\name) of a file by its file reference number, or None (gone / no access)."""
    if frn >= 1 << 63:
        frn -= 1 << 64
    d = FILE_ID_DESCRIPTOR(24, 0, frn, 0)
    h = OpenFileById(hint, ctypes.byref(d), 0, FILE_SHARE_ALL, None, FILE_FLAG_BACKUP_SEMANTICS)
    if h is None or h == INVALID_HANDLE_VALUE:
        return None
    try:
        b = ctypes.create_string_buffer(4 + 65536)
        if not GetFileInformationByHandleEx(h, FileNameInfo, b, len(b)):
            return None
        n = struct.unpack_from("<I", b.raw)[0]
        return b.raw[4:4 + n].decode("utf-16-le", "surrogatepass")
    finally:
        CloseHandle(h)


# ---- elevation, single instance, pipe ownership ----------------------------------------------------
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
IsUserAnAdmin = _fn(shell32, "IsUserAnAdmin", wt.BOOL)
CreateMutexW = _fn(k32, "CreateMutexW", HANDLE, LPVOID, wt.BOOL, wt.LPCWSTR)
OpenProcess = _fn(k32, "OpenProcess", HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
GetNamedPipeServerProcessId = _fn(k32, "GetNamedPipeServerProcessId", wt.BOOL, HANDLE, PDWORD)
OpenProcessToken = _fn(adv, "OpenProcessToken", wt.BOOL, HANDLE, wt.DWORD, ctypes.POINTER(HANDLE))
GetTokenInformation = _fn(adv, "GetTokenInformation", wt.BOOL, HANDLE, ctypes.c_int, LPVOID, wt.DWORD, PDWORD)
ConvertSidToStringSidW = _fn(adv, "ConvertSidToStringSidW", wt.BOOL, LPVOID, ctypes.POINTER(wt.LPWSTR))
LocalFree = _fn(k32, "LocalFree", LPVOID, LPVOID)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x8
TokenUser = 1


def is_admin():
    try:
        return bool(IsUserAnAdmin())
    except Exception:                    # noqa: BLE001
        return False


def single_instance(name):
    """Named mutex; returns the handle (keep it alive) or None if another process holds it."""
    h = CreateMutexW(None, False, name)
    e = ctypes.get_last_error()
    if not h:
        return None
    if e == ERROR_ALREADY_EXISTS:
        CloseHandle(h)
        return None
    return h


def _token_sid(htoken):
    n = wt.DWORD(0)
    GetTokenInformation(htoken, TokenUser, None, 0, ctypes.byref(n))
    if not n.value:
        return None
    b = ctypes.create_string_buffer(n.value)
    if not GetTokenInformation(htoken, TokenUser, b, n.value, ctypes.byref(n)):
        return None
    psid = ctypes.c_void_p.from_buffer(b).value
    s = wt.LPWSTR()
    if not ConvertSidToStringSidW(psid, ctypes.byref(s)):
        return None
    try:
        return s.value
    finally:
        LocalFree(s)


def process_sid(pid=None):
    """String SID of the account a process runs as (default: this process), or None if not allowed to look."""
    if pid is None:
        hp, own = GetCurrentProcess(), False
    else:
        hp, own = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid), True
        if not hp:
            return None
    try:
        ht = HANDLE()
        if not OpenProcessToken(hp, TOKEN_QUERY, ctypes.byref(ht)):
            return None
        try:
            return _token_sid(ht)
        finally:
            CloseHandle(ht)
    finally:
        if own:
            CloseHandle(hp)


OpenSCManagerW = _fn(adv, "OpenSCManagerW", HANDLE, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD)
OpenServiceW = _fn(adv, "OpenServiceW", HANDLE, HANDLE, wt.LPCWSTR, wt.DWORD)
QueryServiceStatusEx = _fn(adv, "QueryServiceStatusEx", wt.BOOL, HANDLE, ctypes.c_int, LPVOID, wt.DWORD, PDWORD)
CloseServiceHandle = _fn(adv, "CloseServiceHandle", wt.BOOL, HANDLE)


def service_pid(name):
    """Process id of a running Windows service (any user may ask), or None."""
    scm = OpenSCManagerW(None, None, 0x1)                # SC_MANAGER_CONNECT
    if not scm:
        return None
    try:
        h = OpenServiceW(scm, name, 0x4)                 # SERVICE_QUERY_STATUS
        if not h:
            return None
        try:
            b = ctypes.create_string_buffer(36)
            n = wt.DWORD(0)
            if not QueryServiceStatusEx(h, 0, b, 36, ctypes.byref(n)):
                return None
            state, pid = struct.unpack_from("<I", b.raw, 4)[0], struct.unpack_from("<I", b.raw, 28)[0]
            return pid if state == 4 and pid else None   # SERVICE_RUNNING
        finally:
            CloseServiceHandle(h)
    finally:
        CloseServiceHandle(scm)


def pipe_server_pid(h):
    pid = wt.DWORD(0)
    if not GetNamedPipeServerProcessId(h, ctypes.byref(pid)):
        return None
    return pid.value
