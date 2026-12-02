"""The index engine and its process wrappers (Windows service via ctypes SCM, per-user background process, console).

Modes:
  --service                 started by the Service Control Manager (LocalSystem): raw MFT read, all files
  --user                    per-user background indexer, no admin rights: folder walk + unprivileged journal
  --console                 the engine in the foreground (backend: mft when elevated, else user)
  --console --backend scan --root D:\\x --pipe ntfs-mcp-dev     dev mode over one folder tree
"""
import argparse
import ctypes
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from ctypes import wintypes as wt

from . import DEFAULT_PIPE, SERVICE_NAME, VERSION, system_data_dir, user_data_dir, user_pipe_name
from . import mft
from . import ops
from . import usn as U
from . import winapi as W
from .index import Index, VolumeIndex, scan_tree, user_scan
from .pipe import PipeServer, PipeTaken

DATA_DIR = system_data_dir()
DEFAULTS = {"volumes": "auto", "exclude": [], "pipe": None, "allow_sid": None, "allow_sids": [], "poll_seconds": 1.0,
            "snapshot_minutes": 15, "create_journal": True, "journal_max_mb": 64, "parallel_scan": True,
            "fallback_rescan_minutes": 30, "backend": None}
JOURNAL_GAP = (W.ERROR_JOURNAL_ENTRY_DELETED, W.ERROR_JOURNAL_DELETE_IN_PROGRESS, W.ERROR_JOURNAL_NOT_ACTIVE,
               W.ERROR_INVALID_PARAMETER)
JOURNAL_RETRIES = 5


def _scan_volume(letter, backend="mft"):
    """Worker: build one volume. mft: raw MFT read (falls back to USN enumeration). user: folder walk."""
    t0 = time.time()
    if backend == "user":
        d = user_scan(letter)
        d["serial"] = W.volume_fs(letter + ":\\")[2]
        d["kind"] = "user"
        return d
    try:
        d = mft.scan(letter)
        kind = "mft"
    except Exception as e:                       # noqa: BLE001
        h = W.open_volume(letter)
        try:
            vd = mft.volume_data(h)
            jd, _ = U.ensure(h, create=False)
        finally:
            W.close(h)
        d = U.enum_scan(letter, vd["mft_valid"] // vd["rec"], jd["next"])
        d["serial"] = vd["serial"]
        d["fallback_reason"] = "%s: %s" % (type(e).__name__, e)
        kind = "enum"
    d["build_seconds"] = round(time.time() - t0, 2)
    d["kind"] = kind
    return d


class Engine:
    def __init__(self, cfg, mode, log):
        self.cfg = cfg
        self.mode = mode
        self.log = log
        self.version = VERSION
        self.index = Index()
        self.stop = threading.Event()
        self.threads = []
        self.server = None
        self.no_journal = set()                  # letters whose journal is unreadable: periodic rescans instead
        self.rescanning = set()
        self.rescan_lock = threading.Lock()
        self._errors = {}
        self.backend = cfg.get("backend") or ("mft" if W.is_admin() else "user")
        os.makedirs(cfg["data_dir"], exist_ok=True)

    # ---- lifecycle ------------------------------------------------------------------------
    def start(self, serve=True):
        """serve=False: no pipe (the MCP server embeds the engine and calls handle() directly)."""
        if serve:
            sddl = self._sddl()
            self.server = PipeServer(self.cfg["pipe"], self.handle, sddl, self.log)
            self.server.claim()                  # raises PipeTaken when another indexer already serves this name
            self.server.start()
            self.log("pipe \\\\.\\pipe\\%s up (%s)" % (self.cfg["pipe"], sddl))
        self.log("backend %s, data %s, admin %s" % (self.backend, self.cfg["data_dir"], W.is_admin()))
        self._spawn(self._boot, "boot")
        self._spawn(self._maintain, "maintain")

    def shutdown(self, save=True):
        self.stop.set()
        if self.server:
            self.server.shutdown()
        if save:
            self.save_all()
        self.log("stopped")

    def _spawn(self, fn, name, *a):
        t = threading.Thread(target=self._guard, args=(fn, name) + a, name=name, daemon=True)
        t.start()
        self.threads.append(t)
        self.threads = [x for x in self.threads if x.is_alive()]
        return t

    def _guard(self, fn, name, *a):
        try:
            fn(*a)
        except Exception:                        # noqa: BLE001
            self.log("thread %s crashed:\n%s" % (name, traceback.format_exc()))

    def _log_once(self, key, msg):
        """Log a repeating error once per distinct message, so a bad disk does not flood the log."""
        if self._errors.get(key) != msg:
            self._errors[key] = msg
            self.log(msg)

    def _sddl(self):
        me = W.process_sid() or current_user_sid()
        sids = [s for s in [self.cfg.get("allow_sid")] + list(self.cfg.get("allow_sids") or []) if s]
        if self.mode == "service":
            if not sids:
                self.log("warning: no allow_sid in config.json, only administrators can query the index")
            aces = "(A;;GA;;;SY)(A;;GA;;;BA)" + "".join("(A;;GRGW;;;%s)" % s for s in dict.fromkeys(sids))
        else:
            aces = "(A;;GA;;;SY)(A;;GA;;;%s)" % me + "".join("(A;;GRGW;;;%s)" % s for s in dict.fromkeys(sids) if s != me)
        return "D:P" + aces

    # ---- boot -----------------------------------------------------------------------------
    def _boot(self):
        if self.backend == "scan":
            for root in self.cfg["roots"]:
                key = os.path.normpath(os.path.abspath(root)).upper()
                self.index.state[key] = "scanning"
                d = scan_tree(root)
                v = VolumeIndex(root[0], "scan", d, prefix=os.path.normpath(os.path.abspath(root)))
                self.index.add(v)
                self.log("scan %s: %d entries in %ss" % (root, v.count(), d["build_seconds"]))
            return
        letters = self._volumes()
        if not letters:
            self.log("no fixed NTFS volumes found")
        todo = []
        for L in letters:
            self.index.state[L + ":\\"] = "loading"
            v = self._load_snapshot(L)
            if v is not None:
                self.index.add(v)
                self._spawn(self._journal, "journal-" + L, v)
            else:
                todo.append(L)
        if not todo:
            return
        pre = {}
        for L in todo:                           # journal position before the scan, so nothing is missed
            self.index.state[L + ":\\"] = "scanning"
            pre[L] = self._journal_start(L)
        done = set()

        def finish(L, r):
            # each volume becomes searchable as soon as its own scan is done (a slow HDD does not hold up the SSD)
            done.add(L)
            if isinstance(r, Exception) or r is None:
                try:
                    r = self._user_scan(L) if self.backend == "user" else _scan_volume(L, "mft")
                except Exception as e:           # noqa: BLE001
                    self.index.state[L + ":\\"] = "error: %s" % e
                    self.log("scan %s: failed: %s" % (L, e))
                    return
            self._install(L, r, pre.get(L))

        if len(todo) > 1 and (self.backend == "user" or self.cfg.get("parallel_scan")):
            try:
                if self.backend == "user":
                    ex = ThreadPoolExecutor(max_workers=min(len(todo), 6))
                    futs = {ex.submit(self._user_scan, L): L for L in todo}
                else:
                    ex = ProcessPoolExecutor(max_workers=min(len(todo), max(1, (os.cpu_count() or 2) - 1)))
                    futs = {ex.submit(_scan_volume, L, "mft"): L for L in todo}
                with ex:
                    for f in as_completed(futs):
                        if self.stop.is_set():
                            return
                        try:
                            r = f.result()
                        except Exception as e:   # noqa: BLE001
                            r = e
                        finish(futs[f], r)
            except Exception as e:               # noqa: BLE001
                self.log("parallel scan failed (%s), scanning one volume at a time" % e)
        for L in todo:
            if self.stop.is_set():
                return
            if L not in done:
                finish(L, None)

    def _user_scan(self, L):
        key = L + ":\\"
        seen = [0]

        def progress(n):
            seen[0] += n
            if key in self.index.volumes:        # rescan: keep serving the old index meanwhile
                self.index.state[key] = "rescanning (old index still served, %d entries so far)" % seen[0]
            else:
                self.index.state[key] = "scanning (%d entries so far)" % seen[0]
        t0 = time.time()
        d = user_scan(L, progress, self.stop)
        d["serial"] = W.volume_fs(key)[2]
        d["kind"] = "user"
        d["build_seconds"] = round(time.time() - t0, 2)
        return d

    def _install(self, L, r, jd):
        if jd:
            r["journal_id"], r["next_usn"] = jd["id"], jd["next"]
        v = VolumeIndex(L, r["kind"], r)
        if r.get("fallback_reason"):
            v.error = "MFT read failed, used USN enumeration: " + r["fallback_reason"]
        if r.get("denied_folders"):
            v.note = "%d folders not readable by this account were skipped" % r["denied_folders"]
        self.index.add(v)
        self.log("indexed %s: %d entries via %s in %ss" % (L, v.count(), r["kind"], r["build_seconds"]))
        if L in self.no_journal or not jd:
            if not jd:
                self.no_journal.add(L)
                v.error = (v.error + "; " if v.error else "") + "no USN journal: refreshed by periodic rescans"
            self._ensure_periodic(L)
        else:
            self._spawn(self._journal, "journal-" + L, v)
        self._save(v)
        return v

    def _journal_start(self, L):
        """Current journal position of a volume (creating the journal when allowed and possible), or None."""
        try:
            if self.backend == "user":
                h = W.open_dir(L + ":\\")
                try:
                    return U.query(h)
                finally:
                    W.close(h)
            h = W.open_volume(L)
            try:
                jd, created = U.ensure(h, self.cfg["create_journal"], int(self.cfg["journal_max_mb"]) << 20)
            finally:
                W.close(h)
            if created:
                self.log("created USN journal on %s:" % L)
            return jd
        except OSError as e:
            self.log("journal unavailable on %s: %s" % (L, e))
            return None

    def _volumes(self):
        want = self.cfg["volumes"]
        if isinstance(want, str):
            want = "auto" if want.strip().lower() in ("", "auto") else want.split(",")
        letters = W.fixed_ntfs_volumes() if want in ("auto", None) else [x.strip().strip(":\\").upper() for x in want]
        ex = {x.strip().strip(":\\").upper() for x in self.cfg.get("exclude") or []}
        return [L for L in letters if L and L not in ex]

    def _snap_path(self, letter):
        return os.path.join(self.cfg["data_dir"], "%s.snapshot" % letter)

    def _load_snapshot(self, L):
        p = self._snap_path(L)
        if not os.path.exists(p) or self.cfg.get("no_snapshot"):
            return None
        try:
            t0 = time.time()
            v = VolumeIndex.load(p)
            if (v.backend or "mft") != self.backend and not (v.backend in ("mft", "enum") and self.backend == "mft"):
                self.log("snapshot %s was made by another backend, rescanning" % L)
                return None
            if self.backend == "user":
                serial = W.volume_fs(L + ":\\")[2]
                h = W.open_dir(L + ":\\")
            else:
                h = W.open_volume(L)
                serial = None
            try:
                if serial is None:
                    serial = mft.volume_data(h)["serial"]
                jd = U.query(h)
            finally:
                W.close(h)
            if v.serial != serial or v.journal_id != jd["id"] or v.next_usn is None or not (jd["first"] <= v.next_usn <= jd["next"]):
                self.log("snapshot %s stale (journal moved on), rescanning" % L)
                return None
            v.build_seconds = round(time.time() - t0, 2)
            self.log("snapshot %s: %d entries loaded in %ss, catching up from USN %d" % (L, v.count(), v.build_seconds, v.next_usn))
            return v
        except Exception as e:                   # noqa: BLE001
            self.log("snapshot %s unusable: %s" % (L, e))
            return None

    # ---- live updates -----------------------------------------------------------------------
    def _journal(self, v):
        """Tail the journal. Transient errors (disk CRC, low memory) are retried with backoff; a volume whose
        journal keeps failing is switched to periodic full rescans instead of silently going stale."""
        L = v.letter
        fails = 0
        while not self.stop.is_set():
            try:
                self._journal_run(v)
                return
            except (OSError, MemoryError) as e:
                if self.index.volumes.get(v.prefix.upper()) is not v:
                    return
                fails += 1
                v.error = "journal read error (%s), retry %d of %d" % (e, fails, JOURNAL_RETRIES)
                self._log_once("journal-" + L, "journal on %s: %s; retrying" % (L, e))
                if fails >= JOURNAL_RETRIES:
                    self.no_journal.add(L)
                    v.error = ("journal on %s is unreadable (%s); refreshed by a full rescan every %s min"
                               % (L, e, self.cfg["fallback_rescan_minutes"]))
                    self.log(v.error)
                    self._ensure_periodic(L)
                    return
                self.stop.wait(min(60, 2 ** fails))

    def _journal_run(self, v):
        L = v.letter
        user = self.backend == "user"
        hint = W.open_dir(L + ":\\")
        h = hint if user else W.open_volume(L)
        buf = ctypes.create_string_buffer(1 << 20)
        poll = float(self.cfg["poll_seconds"])
        read = U.read_unprivileged if user else U.read
        try:
            while not self.stop.is_set():
                if self.index.volumes.get(v.prefix.upper()) is not v:
                    return                       # replaced by a rescan
                try:
                    nxt, recs = read(h, v.next_usn, v.journal_id, buf)
                except OSError as e:
                    if e.winerror in JOURNAL_GAP:
                        self.log("journal on %s: %s, full rescan" % (L, e))
                        self._spawn(self.rescan, "rescan-" + L, L)
                        return
                    raise
                if recs:
                    resolved = None
                    if user:
                        need = v.names_needed(recs)
                        if need:
                            resolved = {}
                            for frn in need:
                                p = W.name_by_id(hint, frn)
                                if p:
                                    resolved[frn] = p.rsplit("\\", 1)[-1]
                    refresh = v.apply_usn(recs, self.index.events, resolved)
                    if refresh:
                        v.refresh_meta(hint, refresh)
                with v.lock:
                    v.next_usn = nxt
                if v.error and v.error.startswith("journal read error"):
                    v.error = None
                    self._errors.pop("journal-" + L, None)
                if not recs:
                    self.stop.wait(poll)
        finally:
            if h is not hint:
                W.close(h)
            W.close(hint)

    def _ensure_periodic(self, L):
        if ("periodic-" + L) in {t.name for t in self.threads if t.is_alive()}:
            return
        self._spawn(self._periodic, "periodic-" + L, L)

    def _periodic(self, L):
        interval = 60 * float(self.cfg["fallback_rescan_minutes"])
        while not self.stop.wait(interval):
            self.rescan(L)

    def rescan(self, L):
        L = L.upper()
        key = L + ":\\"
        with self.rescan_lock:
            if L in self.rescanning:
                return
            self.rescanning.add(L)
        old = self.index.volumes.get(key)
        try:
            jd = None if L in self.no_journal else self._journal_start(L)
            self.index.state[key] = "rescanning (old index still served)" if old else "scanning"
            r = self._user_scan(L) if self.backend == "user" else _scan_volume(L, "mft")
            v = self._install(L, r, jd)
            if old is not None and old.error and L in self.no_journal:
                v.error = old.error
            self.log("rescanned %s: %d entries in %ss" % (L, v.count(), r["build_seconds"]))
        except Exception as e:                   # noqa: BLE001
            self.log("rescan %s failed: %s" % (L, e))
            if old is not None:
                self.index.state[key] = "ready"
                old.error = "rescan failed: %s" % e
            else:
                self.index.state[key] = "error: %s" % e
        finally:
            with self.rescan_lock:
                self.rescanning.discard(L)

    # ---- maintenance ------------------------------------------------------------------------
    def _maintain(self):
        last_snap = time.time()
        while not self.stop.wait(3):
            try:
                for v in list(self.index.ready()):
                    if v.blob is None or (v.dirty and (len(v.dirty) > 20000 or time.time() - v.blob_time > 30)):
                        v.build_blob()
                    if v.kids is None:
                        v.build_kids()
                if time.time() - last_snap > 60 * float(self.cfg["snapshot_minutes"]):
                    self.save_all()
                    last_snap = time.time()
                self._errors.pop("maintain", None)
            except MemoryError:
                self._log_once("maintain", "maintenance: out of memory, retrying in 30 s")
                self.stop.wait(30)
            except Exception as e:               # noqa: BLE001
                self._log_once("maintain", "maintenance error: %s\n%s" % (e, traceback.format_exc()))
                self.stop.wait(10)

    def _save(self, v):
        if v.kind == "scan" or self.cfg.get("no_snapshot"):
            return
        try:
            t0 = time.time()
            v.save(self._snap_path(v.letter))
            self.log("snapshot %s saved in %.1fs" % (v.letter, time.time() - t0))
        except Exception as e:                   # noqa: BLE001
            self.log("snapshot %s failed: %s" % (v.letter, e))

    def save_all(self):
        for v in list(self.index.ready()):
            if v.gen != v.saved_gen:
                self._save(v)

    # ---- requests ---------------------------------------------------------------------------
    def handle(self, req):
        op = req.get("op")
        if op == "ping":
            return {"ok": True, "version": VERSION, "backend": self.backend, "mode": self.mode}
        if op == "status":
            return ops.do_status(self)
        if op == "shutdown":
            if self.mode not in ("user", "console"):
                return {"error": "the system service is stopped with Stop-Service %s" % SERVICE_NAME}
            threading.Timer(0.2, self.stop.set).start()
            return {"ok": True, "message": "stopping"}
        if not self.index.ready():
            return {"error": "the index is still being built", "building": True, "status": ops.do_status(self)}
        if op == "search":
            r = ops.do_search(self.index, req)
        elif op == "folder_sizes":
            r = ops.do_folder_sizes(self.index, req)
        elif op == "recent":
            r = ops.do_recent(self.index, req)
        elif op == "groups":
            r = ops.do_groups(self.index, req)
        elif op == "reindex":
            d = (req.get("drive") or "").strip().strip(":\\").upper()
            if self.backend == "scan" or len(d) != 1:
                return {"error": "reindex needs drive (one letter)"}
            if d + ":\\" not in self.index.state:
                return {"error": "drive %s: is not indexed" % d}
            self._spawn(self.rescan, "rescan-" + d, d)
            return {"ok": True, "message": "rescan of %s: started; the old index is served until it finishes" % d}
        else:
            return {"error": "unknown op %r" % op}
        building = self.index.building()
        if building and isinstance(r, dict):
            r["still_indexing"] = building
        return r


# ---- helpers ------------------------------------------------------------------------------------
def current_user_sid():
    sid = W.process_sid()
    if sid:
        return sid
    import subprocess
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True).stdout
    return out.strip().split(",")[-1].strip('"')


def load_config(data_dir, overrides):
    cfg = dict(DEFAULTS)
    p = os.path.join(data_dir, "config.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except (OSError, ValueError) as e:
            sys.stderr and print("config.json ignored: %s" % e, file=sys.stderr)
    cfg.update({k: v for k, v in overrides.items() if v is not None})
    cfg["data_dir"] = data_dir
    return cfg


def make_logger(path):
    lock = threading.Lock()

    def log(msg):
        line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with lock:
            try:
                if os.path.exists(path) and os.path.getsize(path) > 5 << 20:
                    os.replace(path, path + ".1")
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
            if sys.stderr:
                try:
                    print(line, file=sys.stderr, flush=True)
                except Exception:                # noqa: BLE001
                    pass
    return log


# ---- Service Control Manager ---------------------------------------------------------------------
SERVICE_WIN32_OWN_PROCESS = 0x10
STOPPED, START_PENDING, STOP_PENDING, RUNNING = 1, 2, 3, 4
CTRL_STOP, CTRL_INTERROGATE, CTRL_SHUTDOWN, CTRL_PRESHUTDOWN = 1, 4, 5, 0xF


class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [(n, wt.DWORD) for n in ("dwServiceType", "dwCurrentState", "dwControlsAccepted", "dwWin32ExitCode",
                                        "dwServiceSpecificExitCode", "dwCheckPoint", "dwWaitHint")]


SERVICE_MAIN = ctypes.WINFUNCTYPE(None, wt.DWORD, ctypes.POINTER(wt.LPWSTR))
HANDLER_EX = ctypes.WINFUNCTYPE(wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p)


class SERVICE_TABLE_ENTRYW(ctypes.Structure):
    _fields_ = [("lpServiceName", wt.LPWSTR), ("lpServiceProc", SERVICE_MAIN)]


RegisterServiceCtrlHandlerExW = W._fn(W.adv, "RegisterServiceCtrlHandlerExW", ctypes.c_void_p, wt.LPCWSTR, HANDLER_EX, ctypes.c_void_p)
SetServiceStatus = W._fn(W.adv, "SetServiceStatus", wt.BOOL, ctypes.c_void_p, ctypes.POINTER(SERVICE_STATUS))
StartServiceCtrlDispatcherW = W._fn(W.adv, "StartServiceCtrlDispatcherW", wt.BOOL, ctypes.POINTER(SERVICE_TABLE_ENTRYW))


def _start_serving(eng, log):
    """Start the engine; if the pipe name is squatted, keep retrying instead of exiting (service mode)."""
    while True:
        try:
            eng.start()
            return
        except PipeTaken as e:
            log("%s; retrying in 10 s (another process created the pipe first)" % e)
            if eng.stop.wait(10):
                return


def run_service(cfg, log):
    status = SERVICE_STATUS(SERVICE_WIN32_OWN_PROCESS, START_PENDING, 0, 0, 0, 0, 30000)
    hs = [None]
    done = threading.Event()
    how = {"save": True}

    def set_state(state, wait=0):
        status.dwCurrentState = state
        status.dwControlsAccepted = (1 | 4) if state == RUNNING else 0
        status.dwCheckPoint = 0 if state in (RUNNING, STOPPED) else status.dwCheckPoint + 1
        status.dwWaitHint = wait
        SetServiceStatus(hs[0], ctypes.byref(status))

    @HANDLER_EX
    def handler(ctrl, _evt, _data, _ctx):
        if ctrl in (CTRL_STOP, CTRL_SHUTDOWN):
            how["save"] = ctrl == CTRL_STOP          # on OS shutdown exit fast; the journal covers the gap
            set_state(STOP_PENDING, 60000)
            done.set()
            return 0
        if ctrl == CTRL_INTERROGATE:
            return 0
        return 120

    @SERVICE_MAIN
    def service_main(_argc, _argv):
        hs[0] = RegisterServiceCtrlHandlerExW(SERVICE_NAME, handler, None)
        set_state(START_PENDING, 30000)
        try:
            eng = Engine(cfg, "service", log)
            threading.Thread(target=_start_serving, args=(eng, log), daemon=True).start()
            set_state(RUNNING)
            log("service running (v%s)" % VERSION)
            done.wait()
            eng.shutdown(save=how["save"])
        except Exception:                            # noqa: BLE001
            log("service failed:\n" + traceback.format_exc())
            status.dwWin32ExitCode = 1064
        set_state(STOPPED)

    run_service.keep = (handler, service_main)        # keep callbacks alive
    table = (SERVICE_TABLE_ENTRYW * 2)(SERVICE_TABLE_ENTRYW(SERVICE_NAME, service_main),
                                       SERVICE_TABLE_ENTRYW(None, ctypes.cast(None, SERVICE_MAIN)))
    if not StartServiceCtrlDispatcherW(table):
        raise W.err()


def system_service_answers():
    from . import SYSTEM_SID
    from .pipe import ServiceUnavailable, request
    try:
        r = request(DEFAULT_PIPE, {"op": "ping"}, timeout=10, owner_sids={SYSTEM_SID})
        return bool(r.get("ok"))
    except (ServiceUnavailable, OSError, ValueError):
        return False


def user_config(overrides=None):
    """Config of the per-user indexer (no admin): data in %LOCALAPPDATA%\\ntfs-mcp, pipe named after the account."""
    d = user_data_dir()
    os.makedirs(d, exist_ok=True)
    over = {"backend": "user", "pipe": user_pipe_name(current_user_sid())}
    over.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return load_config(d, over)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ntfs_service", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--service", action="store_true", help="run under the Service Control Manager")
    ap.add_argument("--user", action="store_true", help="per-user background indexer (no admin rights)")
    ap.add_argument("--console", action="store_true", help="run in the foreground")
    ap.add_argument("--backend", choices=["mft", "user", "scan"], default=None)
    ap.add_argument("--root", action="append", help="scan backend: folder(s) to index")
    ap.add_argument("--volumes", help="comma list, e.g. C,D (default: all fixed NTFS)")
    ap.add_argument("--pipe")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--no-snapshot", action="store_true")
    a = ap.parse_args(argv)
    over = {"pipe": a.pipe, "backend": a.backend, "roots": a.root, "no_snapshot": a.no_snapshot or None,
            "volumes": a.volumes.split(",") if a.volumes else None}
    if a.user:
        cfg = user_config(over)
        if a.data_dir:
            cfg["data_dir"] = a.data_dir
    else:
        data_dir = a.data_dir or (DATA_DIR if (a.service or W.is_admin()) else user_data_dir())
        cfg = load_config(data_dir, over)
        if not cfg.get("pipe"):
            cfg["pipe"] = DEFAULT_PIPE if (a.service or W.is_admin()) else user_pipe_name(current_user_sid())
    if cfg.get("backend") == "scan" and not cfg.get("roots"):
        ap.error("--backend scan needs --root")
    os.makedirs(cfg["data_dir"], exist_ok=True)
    log = make_logger(os.path.join(cfg["data_dir"], "service.log"))
    if a.service:
        try:
            run_service(cfg, log)
        except Exception:                            # noqa: BLE001
            log("dispatcher failed:\n" + traceback.format_exc())
            raise
        return 0
    eng = Engine(cfg, "user" if a.user else "console", log)
    try:
        eng.start()
    except PipeTaken as e:
        log("%s: an indexer is already running, exiting" % e)
        return 0
    log("%s mode (v%s); %s" % (eng.mode, VERSION, "Ctrl+C to stop" if a.console else "running in the background"))
    last_check = time.time()
    try:
        while not eng.stop.wait(1):
            if a.user and time.time() - last_check > 300:
                last_check = time.time()
                if system_service_answers():
                    log("the NtfsMcpIndex system service is running; this per-user indexer is not needed, exiting")
                    break
    except KeyboardInterrupt:
        pass
    eng.shutdown()
    return 0
