"""How the MCP server reaches an index, best first:

1. the NtfsMcpIndex system service (admin install: every file, raw MFT read), pipe owned by SYSTEM;
2. this account's background indexer (no admin needed), pipe owned by this account;
3. start that background indexer now (hidden, detached) and wait for it;
4. last resort: run the engine inside this process (when starting a process is blocked).

Pipe owners are checked, so a pipe that someone else created under the same name is never trusted.
"""
import os
import subprocess
import sys
import threading
import time

from . import DEFAULT_PIPE, SYSTEM_SID, user_data_dir, user_pipe_name
from . import winapi as W
from .pipe import PipeMissing, ServiceUnavailable, WrongOwner, request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_WAIT = float(os.environ.get("NTFS_MCP_BUILD_WAIT", "25"))      # seconds a call waits for a first build


class Unavailable(Exception):
    pass


class Client:
    def __init__(self):
        self.lock = threading.Lock()
        self.route = None                    # ("pipe", name, owners) | ("embedded", engine)
        self.notes = []
        self.me = W.process_sid()
        self.spawned_at = 0.0
        self.forced = os.environ.get("NTFS_MCP_PIPE")      # dev/testing: talk only to this pipe

    # ---- discovery ---------------------------------------------------------------------------
    def _candidates(self):
        if self.forced:
            return [(self.forced, None)]
        out = [] if os.environ.get("NTFS_MCP_SKIP_SERVICE") == "1" else [(DEFAULT_PIPE, {SYSTEM_SID})]
        if self.me:
            out.append((user_pipe_name(self.me), {self.me}))
        return out

    def _try_pipes(self):
        last = None
        self.system_missing = False
        for name, owners in self._candidates():
            try:
                request(name, {"op": "ping"}, timeout=10, owner_sids=owners)
                return ("pipe", name, owners)
            except WrongOwner as e:
                self.notes.append(str(e))
                last = e
            except PipeMissing as e:
                if name == DEFAULT_PIPE:
                    self.system_missing = True
                last = e
            except ServiceUnavailable as e:
                if name == DEFAULT_PIPE and "denied" in str(e).lower():
                    self.notes.append("the system service does not allow this Windows account (allow_sid in "
                                      "C:\\ProgramData\\ntfs-mcp\\config.json); using a per-user index instead")
                last = e
        raise Unavailable(str(last) if last else "no index pipe")

    def _discover(self):
        try:
            return self._try_pipes()
        except Unavailable:
            if self.forced:
                raise
        if self.system_missing and service_state() in ("start_pending", "running"):
            deadline = time.time() + 20          # the system service is starting (e.g. just after boot): wait for it
            while time.time() < deadline:
                time.sleep(0.5)
                try:
                    return self._try_pipes()
                except Unavailable:
                    pass
        if os.environ.get("NTFS_MCP_NO_SPAWN") != "1":
            err = start_user_indexer()
            if err is None:
                self.spawned_at = time.time()
                deadline = time.time() + 15
                while time.time() < deadline:
                    time.sleep(0.25)
                    try:
                        return self._try_pipes()
                    except Unavailable:
                        pass
                self.notes.append("the background indexer did not come up within 15 s; using an in-process index")
            else:
                self.notes.append("could not start the background indexer (%s); using an in-process index" % err)
        return ("embedded", start_embedded())

    def _route(self, refresh=False):
        with self.lock:
            if self.route is None or refresh:
                self.route = self._discover()
            return self.route

    def describe(self):
        r = self._route()
        if r[0] == "embedded":
            return {"route": "embedded", "detail": "index runs inside the MCP server process (no background indexer)"}
        kind = "system service" if r[1] == DEFAULT_PIPE and not self.forced else "per-user indexer" if not self.forced else "dev pipe"
        return {"route": kind, "pipe": r[1]}

    # ---- calls -------------------------------------------------------------------------------
    def _once(self, payload, timeout):
        r = self._route()
        if r[0] == "embedded":
            return r[1].handle(payload)
        try:
            return request(r[1], payload, timeout=timeout, owner_sids=r[2])
        except ServiceUnavailable:
            r = self._route(refresh=True)        # the service may have stopped: rediscover once
            if r[0] == "embedded":
                return r[1].handle(payload)
            return request(r[1], payload, timeout=timeout, owner_sids=r[2])

    def call(self, payload, timeout=120, wait=True):
        """Send one request. While the index is first being built, wait up to BUILD_WAIT seconds."""
        deadline = time.time() + (BUILD_WAIT if wait else 0)
        while True:
            try:
                resp = self._once(payload, timeout)
            except (ServiceUnavailable, Unavailable) as e:
                raise Unavailable(str(e))
            if not (isinstance(resp, dict) and resp.get("building")) or time.time() >= deadline:
                return resp
            time.sleep(1.0)


def service_state():
    """State of the NtfsMcpIndex service (running, start_pending, stopped...) or None if it is not installed."""
    try:
        r = subprocess.run(["sc.exe", "query", "NtfsMcpIndex"], capture_output=True, text=True, timeout=10,
                           creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if "STATE" in line:
            return line.split()[-1].lower()
    return "unknown"


def pythonw():
    exe = sys.executable
    d, b = os.path.split(exe)
    if b.lower() == "python.exe" and os.path.exists(os.path.join(d, "pythonw.exe")):
        return os.path.join(d, "pythonw.exe")
    return exe


def user_indexer_command():
    script = os.path.join(HERE, "ntfs_service.py")
    if os.path.exists(script):                                  # a copy of the code
        return [pythonw(), "-I", "-B", script, "--user"]
    return [pythonw(), "-I", "-B", "-m", "ntfsindex.indexer", "--user"]   # installed package (pip / uv / uvx)


def start_user_indexer():
    """Start this account's background indexer, detached from the caller. Returns None or an error text."""
    cmd = user_indexer_command()
    DETACHED_PROCESS, NEW_GROUP, BREAKAWAY, NO_WINDOW = 0x8, 0x200, 0x01000000, 0x08000000
    base = NEW_GROUP | NO_WINDOW | DETACHED_PROCESS
    os.makedirs(user_data_dir(), exist_ok=True)
    last = None
    for flags in (base | BREAKAWAY, base):     # breakaway: survive the MCP host's job object when it allows it
        try:
            subprocess.Popen(cmd, creationflags=flags, close_fds=True, cwd=user_data_dir(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return None
        except OSError as e:
            last = e
    return str(last)


_embedded = None
_embedded_lock = threading.Lock()


def start_embedded():
    global _embedded
    with _embedded_lock:
        if _embedded is None:
            from .service import Engine, make_logger, user_config
            cfg = user_config()
            log = make_logger(os.path.join(cfg["data_dir"], "embedded.log"))
            eng = Engine(cfg, "embedded", log)
            # stderr of an MCP stdio server is the client's log; keep it quiet
            eng.start(serve=False)
            _embedded = eng
        return _embedded
