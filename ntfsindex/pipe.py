"""JSON lines over a local named pipe. Server (ctypes) for the indexer, client (plain open) for the MCP server."""
import ctypes
import json
import msvcrt
import threading
import time
from ctypes import wintypes as wt

from . import winapi as W

PIPE_ACCESS_DUPLEX = 3
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_REJECT_REMOTE_CLIENTS = 0x8
MAX_REQUEST = 4 << 20


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wt.BOOL)]


CreateNamedPipeW = W._fn(W.k32, "CreateNamedPipeW", W.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD,
                         wt.DWORD, wt.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES))
ConnectNamedPipe = W._fn(W.k32, "ConnectNamedPipe", wt.BOOL, W.HANDLE, ctypes.c_void_p)
DisconnectNamedPipe = W._fn(W.k32, "DisconnectNamedPipe", wt.BOOL, W.HANDLE)
FlushFileBuffers = W._fn(W.k32, "FlushFileBuffers", wt.BOOL, W.HANDLE)
WaitNamedPipeW = W._fn(W.k32, "WaitNamedPipeW", wt.BOOL, wt.LPCWSTR, wt.DWORD)
CancelIoEx = W._fn(W.k32, "CancelIoEx", wt.BOOL, W.HANDLE, ctypes.c_void_p)
ConvertSddl = W._fn(W.adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wt.BOOL, wt.LPCWSTR, wt.DWORD,
                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD))


def pipe_path(name):
    return "\\\\.\\pipe\\" + name


def _sa(sddl):
    sd = ctypes.c_void_p()
    if not ConvertSddl(sddl, 1, ctypes.byref(sd), None):
        raise W.err()
    return SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)


class PipeTaken(OSError):
    """Another process already owns this pipe name."""


class PipeServer:
    def __init__(self, name, handler, sddl, log=print):
        self.name = name
        self.path = pipe_path(name)
        self.handler = handler
        self.sa = _sa(sddl)
        self.stop = threading.Event()
        self.log = log
        self.thread = None
        self._first = None

    def claim(self):
        """Create the first pipe instance now. Raises PipeTaken if the name is already in use."""
        try:
            self._first = self._create(True)
        except OSError as e:
            if e.winerror in (W.ERROR_ACCESS_DENIED, W.ERROR_PIPE_BUSY):
                raise PipeTaken(e.winerror, "pipe %s is already in use by another process" % self.path)
            raise

    def start(self):
        if self._first is None:
            self.claim()
        self.thread = threading.Thread(target=self._loop, name="pipe-accept", daemon=True)
        self.thread.start()

    def _create(self, first):
        flags = PIPE_ACCESS_DUPLEX | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        h = CreateNamedPipeW(self.path, flags, PIPE_REJECT_REMOTE_CLIENTS, 255, 1 << 16, 1 << 16, 0,
                             ctypes.byref(self.sa))
        if h is None or h == W.INVALID_HANDLE_VALUE:
            raise W.err()
        return h

    def _loop(self):
        while not self.stop.is_set():
            if self._first is not None:
                h, self._first = self._first, None
            else:
                try:
                    h = self._create(False)
                except OSError as e:
                    self.log("pipe create failed: %s" % e)
                    self.stop.wait(2)
                    continue
            ok = ConnectNamedPipe(h, None)
            if not ok and ctypes.get_last_error() != W.ERROR_PIPE_CONNECTED:
                W.CloseHandle(h)
                continue
            if self.stop.is_set():
                W.CloseHandle(h)
                break
            threading.Thread(target=self._client, args=(h,), name="pipe-client", daemon=True).start()

    def _read_line(self, h, pending):
        buf = ctypes.create_string_buffer(1 << 16)
        n = wt.DWORD(0)
        while b"\n" not in pending:
            if not W.ReadFile(h, buf, len(buf), ctypes.byref(n), None):
                if ctypes.get_last_error() != W.ERROR_MORE_DATA:
                    return None, pending
            if n.value == 0:
                return None, pending
            pending += buf.raw[:n.value]
            if len(pending) > MAX_REQUEST:
                return None, b""
        line, _, rest = pending.partition(b"\n")
        return line, rest

    def _write(self, h, data):
        n = wt.DWORD(0)
        view = memoryview(data)
        while view:
            chunk = bytes(view[:1 << 20])
            if not W.WriteFile(h, chunk, len(chunk), ctypes.byref(n), None):
                return False
            view = view[n.value:]
        return True

    def _client(self, h):
        pending = b""
        try:
            while True:
                line, pending = self._read_line(h, pending)
                if line is None:
                    break
                try:
                    req = json.loads(line)
                    resp = self.handler(req)
                except MemoryError:
                    resp = {"error": "the index service is out of memory; try a narrower request"}
                except Exception as e:      # noqa: BLE001 - every error goes back to the caller
                    resp = {"error": "%s: %s" % (type(e).__name__, e)}
                try:
                    data = json.dumps(resp, ensure_ascii=True, separators=(",", ":"), default=str).encode() + b"\n"
                except (TypeError, ValueError) as e:
                    data = json.dumps({"error": "reply not serializable: %s" % e}).encode() + b"\n"
                if not self._write(h, data):
                    break
        finally:
            FlushFileBuffers(h)
            DisconnectNamedPipe(h)
            W.CloseHandle(h)

    def shutdown(self):
        self.stop.set()
        try:                                   # wake the blocking ConnectNamedPipe
            with open(self.path, "r+b", buffering=0):
                pass
        except OSError:
            pass


class ServiceUnavailable(Exception):
    pass


class WrongOwner(ServiceUnavailable):
    pass


class PipeMissing(ServiceUnavailable):
    """Nobody serves this pipe (yet)."""


def trusted_server(pid, owner_sids):
    """True when the process serving a pipe may be trusted: it runs as one of owner_sids, or (for the SYSTEM
    account, whose token a normal user cannot read) it is the NtfsMcpIndex service itself."""
    from . import SERVICE_NAME, SYSTEM_SID
    if not pid:
        return False
    sid = W.process_sid(pid)
    if sid is not None:
        return sid in owner_sids
    return SYSTEM_SID in owner_sids and W.service_pid(SERVICE_NAME) == pid


def request(name, payload, timeout=120, owner_sids=None):
    """One request/response over the pipe.

    owner_sids: if given, the process serving the pipe must run as one of these accounts (see trusted_server),
    so a pipe created by someone else under the same name is never trusted.
    """
    path = pipe_path(name)
    deadline = time.time() + min(timeout, 30)
    while True:
        try:
            f = open(path, "r+b", buffering=0)
            break
        except FileNotFoundError:
            raise PipeMissing("pipe %s not found" % path)
        except OSError as e:
            if getattr(e, "winerror", None) == W.ERROR_PIPE_BUSY and time.time() < deadline:
                WaitNamedPipeW(path, 2000)
                continue
            raise ServiceUnavailable("cannot open %s: %s" % (path, e))
    with f:
        h = msvcrt.get_osfhandle(f.fileno())
        if owner_sids:
            pid = W.pipe_server_pid(h)
            if not trusted_server(pid, owner_sids):
                raise WrongOwner("pipe %s is served by an unexpected process (pid %s, account %s); ignoring it"
                                 % (path, pid, (W.process_sid(pid) if pid else None) or "unknown"))
        timer = threading.Timer(timeout, lambda: CancelIoEx(h, None))
        timer.daemon = True
        timer.start()
        try:
            f.write(json.dumps(payload).encode() + b"\n")
            chunks = []
            while True:
                c = f.read(1 << 20)
                if not c:
                    break
                chunks.append(c)
                if c.endswith(b"\n"):
                    break
        except OSError as e:
            if getattr(e, "winerror", None) == 995:      # ERROR_OPERATION_ABORTED: our timer fired
                raise ServiceUnavailable("the index did not answer within %d s" % timeout)
            raise ServiceUnavailable("pipe error: %s" % e)
        finally:
            timer.cancel()
    data = b"".join(chunks)
    if not data:
        raise ServiceUnavailable("empty reply from the index")
    return json.loads(data)
