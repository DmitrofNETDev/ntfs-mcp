"""The index engine and its Windows service wrapper (SCM via ctypes, no pywin32).

Modes:
  --service                 started by the Service Control Manager (LocalSystem)
  --console                 same engine in the foreground (run elevated for MFT access)
  --console --backend scan --root D:\\x --pipe ntfs-mcp-dev     dev mode, no admin needed
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from ctypes import wintypes as wt

from . import DEFAULT_PIPE, SERVICE_NAME, VERSION
from . import mft
from . import ops
from . import usn as U
from . import winapi as W
from .index import Index, VolumeIndex, scan_tree
from .pipe import PipeServer

DATA_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "ntfs-mcp")
DEFAULTS = {"volumes": "auto", "exclude": [], "pipe": DEFAULT_PIPE, "allow_sid": None, "poll_seconds": 1.0,
            "snapshot_minutes": 15, "create_journal": True, "journal_max_mb": 64, "parallel_scan": True}


def _scan_volume(letter):
    """Worker: full MFT read (falls back to USN enumeration). Runs in a child process."""
    t0 = time.time()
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
        os.makedirs(cfg["data_dir"], exist_ok=True)

    # ---- lifecycle ------------------------------------------------------------------------
    def start(self):
        sddl = self._sddl()
        self.server = PipeServer(self.cfg["pipe"], self.handle, sddl, self.log)
        self.server.start()
        self.log("pipe \\\\.\\pipe\\%s up (%s)" % (self.cfg["pipe"], sddl))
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
        return t

    def _guard(self, fn, name, *a):
        try:
            fn(*a)
        except Exception:                        # noqa: BLE001
            self.log("thread %s crashed:\n%s" % (name, traceback.format_exc()))

    def _sddl(self):
        sid = self.cfg.get("allow_sid") or current_user_sid()
        return "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;%s)" % sid

    # ---- boot -----------------------------------------------------------------------------
    def _boot(self):
        if self.cfg.get("backend") == "scan":
            for root in self.cfg["roots"]:
                key = os.path.normpath(root).upper()
                self.index.state[key] = "scanning"
                d = scan_tree(root)
                v = VolumeIndex(root[0], "scan", d, prefix=os.path.normpath(os.path.abspath(root)))
                self.index.add(v)
                self.log("scan %s: %d entries in %ss" % (root, v.count(), d["build_seconds"]))
            return
        letters = self._volumes()
        todo = []
        for L in letters:
            key = L + ":\\"
            self.index.state[key] = "loading"
            v = self._load_snapshot(L)
            if v is not None:
                self.index.add(v)
                self._spawn(self._journal, "journal-" + L, v)
            else:
                todo.append(L)
        if not todo:
            return
        pre = {}
        for L in todo:                       # journal position before the scan, so nothing is missed
            self.index.state[L + ":\\"] = "scanning"
            try:
                h = W.open_volume(L)
                try:
                    jd, created = U.ensure(h, self.cfg["create_journal"], self.cfg["journal_max_mb"] << 20)
                finally:
                    W.close(h)
                if created:
                    self.log("created USN journal on %s:" % L)
                pre[L] = jd
            except OSError as e:
                pre[L] = None
                self.log("journal unavailable on %s: %s" % (L, e))
        results = {}
        if self.cfg.get("parallel_scan") and len(todo) > 1:
            try:
                with ProcessPoolExecutor(max_workers=min(len(todo), max(1, (os.cpu_count() or 2) - 1))) as ex:
                    futs = {L: ex.submit(_scan_volume, L) for L in todo}
                    for L, f in futs.items():
                        try:
                            results[L] = f.result()
                        except Exception as e:   # noqa: BLE001
                            results[L] = e
            except Exception as e:               # noqa: BLE001
                self.log("process pool failed (%s), scanning in-process" % e)
        for L in todo:
            if self.stop.is_set():
                return
            r = results.get(L)
            if r is None or isinstance(r, Exception):
                try:
                    r = _scan_volume(L)
                except Exception as e:           # noqa: BLE001
                    self.index.state[L + ":\\"] = "error: %s" % e
                    self.log("scan %s: failed: %s" % (L, e))
                    continue
            jd = pre.get(L)
            if jd:
                r["journal_id"], r["next_usn"] = jd["id"], jd["next"]
            v = VolumeIndex(L, r["kind"], r)
            if r.get("fallback_reason"):
                v.error = "MFT read failed, used USN enumeration: " + r["fallback_reason"]
            self.index.add(v)
            self.log("indexed %s: %d entries via %s in %ss" % (L, v.count(), r["kind"], r["build_seconds"]))
            if jd:
                self._spawn(self._journal, "journal-" + L, v)
            self._save(v)

    def _volumes(self):
        want = self.cfg["volumes"]
        letters = W.fixed_ntfs_volumes() if want in ("auto", None) else [x.strip(":\\").upper() for x in want]
        ex = {x.strip(":\\").upper() for x in self.cfg.get("exclude") or []}
        return [L for L in letters if L not in ex]

    def _snap_path(self, letter):
        return os.path.join(self.cfg["data_dir"], "%s.snapshot" % letter)

    def _load_snapshot(self, L):
        p = self._snap_path(L)
        if not os.path.exists(p):
            return None
        try:
            t0 = time.time()
            v = VolumeIndex.load(p)
            h = W.open_volume(L)
            try:
                vd = mft.volume_data(h)
                jd = U.query(h)
            finally:
                W.close(h)
            if v.serial != vd["serial"] or v.journal_id != jd["id"] or not (jd["first"] <= v.next_usn <= jd["next"]):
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
        L = v.letter
        h = W.open_volume(L)
        hint = W.open_dir(L + ":\\")
        buf = ctypes.create_string_buffer(1 << 20)
        poll = float(self.cfg["poll_seconds"])
        try:
            while not self.stop.is_set():
                try:
                    nxt, recs = U.read(h, v.next_usn, v.journal_id, buf)
                except OSError as e:
                    if e.winerror in (W.ERROR_JOURNAL_ENTRY_DELETED, W.ERROR_JOURNAL_DELETE_IN_PROGRESS,
                                      W.ERROR_JOURNAL_NOT_ACTIVE, 87):
                        self.log("journal on %s: %s, full rescan" % (L, e))
                        self._spawn(self.rescan, "rescan-" + L, L)
                        return
                    raise
                if self.index.volumes.get(v.prefix.upper()) is not v:
                    return                       # replaced by a rescan
                if recs:
                    refresh = v.apply_usn(recs, self.index.events)
                    if refresh:
                        v.refresh_meta(hint, refresh)
                with v.lock:
                    v.next_usn = nxt
                if not recs:
                    self.stop.wait(poll)
        finally:
            W.close(h)
            W.close(hint)

    def rescan(self, L):
        key = L.upper() + ":\\"
        try:
            os.remove(self._snap_path(L.upper()))
        except OSError:
            pass
        h = W.open_volume(L)
        try:
            jd, _ = U.ensure(h, self.cfg["create_journal"], self.cfg["journal_max_mb"] << 20)
        finally:
            W.close(h)
        self.index.state[key] = "rescanning (old index still served)"
        r = _scan_volume(L)
        r["journal_id"], r["next_usn"] = jd["id"], jd["next"]
        v = VolumeIndex(L, r["kind"], r)
        self.index.add(v)
        self.log("rescanned %s: %d entries in %ss" % (L, v.count(), r["build_seconds"]))
        self._spawn(self._journal, "journal-" + L, v)
        self._save(v)

    # ---- maintenance ------------------------------------------------------------------------
    def _maintain(self):
        last_snap = time.time()
        while not self.stop.wait(3):
            for v in list(self.index.ready()):
                if v.blob is None or (v.dirty and (len(v.dirty) > 20000 or time.time() - v.blob_time > 30)):
                    v.build_blob()
                if v.kids is None:
                    v.build_kids()
            if time.time() - last_snap > 60 * float(self.cfg["snapshot_minutes"]):
                self.save_all()
                last_snap = time.time()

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
            return {"ok": True, "version": VERSION}
        if op == "status":
            return ops.do_status(self)
        if not self.index.ready():
            return {"error": "index is still building", "status": ops.do_status(self)}
        if op == "search":
            return ops.do_search(self.index, req)
        if op == "folder_sizes":
            return ops.do_folder_sizes(self.index, req)
        if op == "recent":
            return ops.do_recent(self.index, req)
        if op == "groups":
            return ops.do_groups(self.index, req)
        if op == "reindex":
            d = (req.get("drive") or "").strip(":\\").upper()
            if self.cfg.get("backend") == "scan" or len(d) != 1:
                return {"error": "reindex needs drive (one letter) on the MFT backend"}
            self._spawn(self.rescan, "rescan-" + d, d)
            return {"ok": True, "message": "rescan of %s: started; the old index is served until it finishes" % d}
        return {"error": "unknown op %r" % op}


# ---- helpers ------------------------------------------------------------------------------------
def current_user_sid():
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True).stdout
    return out.strip().split(",")[-1].strip('"')


def load_config(data_dir, overrides):
    cfg = dict(DEFAULTS)
    p = os.path.join(data_dir, "config.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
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
        eng = None
        try:
            eng = Engine(cfg, "service", log)
            eng.start()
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


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ntfs_service", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--service", action="store_true")
    ap.add_argument("--console", action="store_true")
    ap.add_argument("--backend", choices=["mft", "scan"], default=None)
    ap.add_argument("--root", action="append", help="scan backend: folder(s) to index")
    ap.add_argument("--volumes", help="comma list, e.g. C,D (default: all fixed NTFS)")
    ap.add_argument("--pipe")
    ap.add_argument("--data-dir", default=DATA_DIR)
    ap.add_argument("--no-snapshot", action="store_true")
    a = ap.parse_args(argv)
    over = {"pipe": a.pipe, "backend": a.backend, "roots": a.root, "no_snapshot": a.no_snapshot or None,
            "volumes": a.volumes.split(",") if a.volumes else None}
    cfg = load_config(a.data_dir, over)
    if cfg.get("backend") == "scan" and not cfg.get("roots"):
        ap.error("--backend scan needs --root")
    log = make_logger(os.path.join(a.data_dir, "service.log"))
    if a.service:
        try:
            run_service(cfg, log)
        except Exception:                            # noqa: BLE001
            log("dispatcher failed:\n" + traceback.format_exc())
            raise
        return
    eng = Engine(cfg, "console", log)
    eng.start()
    log("console mode; Ctrl+C to stop")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    eng.shutdown()
