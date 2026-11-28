"""JSON-lines over a local named pipe. Server (ctypes) for the service, client (plain open) for the MCP server."""
import ctypes
import json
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
ConvertSddl = W._fn(W.adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wt.BOOL, wt.LPCWSTR, wt.DWORD,
                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD))


def pipe_path(name):
    return "\\\\.\\pipe\\" + name


def _sa(sddl):
    sd = ctypes.c_void_p()
    if not ConvertSddl(sddl, 1, ctypes.byref(sd), None):
        raise W.err()
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
    return sa


class PipeServer:
    def __init__(self, name, handler, sddl, log=print):
        self.name = name
        self.path = pipe_path(name)
        self.handler = handler
        self.sa = _sa(sddl)
        self.stop = threading.Event()
        self.log = log
        self.thread = None

    def start(self):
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
        first = True
        while not self.stop.is_set():
            try:
                h = self._create(first)
            except OSError as e:
                self.log("pipe create failed: %s" % e)
                time.sleep(2)
                continue
            first = False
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
                e = ctypes.get_last_error()
                if e != W.ERROR_MORE_DATA:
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
                except Exception as e:      # noqa: BLE001 - every error goes back to the caller
                    resp = {"error": "%s: %s" % (type(e).__name__, e)}
                if not self._write(h, json.dumps(resp, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"):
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


def request(name, payload, timeout=60):
    path = pipe_path(name)
    deadline = time.time() + timeout
    while True:
        try:
            f = open(path, "r+b", buffering=0)
            break
        except FileNotFoundError:
            raise ServiceUnavailable("index service pipe %s not found" % path)
        except OSError as e:
            if getattr(e, "winerror", None) == W.ERROR_PIPE_BUSY and time.time() < deadline:
                WaitNamedPipeW(path, 2000)
                continue
            raise ServiceUnavailable("cannot open %s: %s" % (path, e))
    with f:
        f.write(json.dumps(payload).encode() + b"\n")
        chunks = []
        while True:
            c = f.read(1 << 20)
            if not c:
                break
            chunks.append(c)
            if c.endswith(b"\n"):
                break
    data = b"".join(chunks)
    if not data:
        raise ServiceUnavailable("empty reply from index service")
    return json.loads(data)
