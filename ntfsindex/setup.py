"""Setup helpers behind `python mcp_server.py --install / --uninstall / --doctor` (standard library only).

- registers the MCP server with Claude Code (the `claude` CLI when present, else ~/.claude.json) and, when it is
  installed, Claude Desktop;
- starts the per-user background indexer and makes it start at logon (HKCU Run key, no admin rights);
- --doctor explains in plain words what works and what to do about what does not.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import time

from . import RUN_KEY_NAME, SERVICE_NAME, VERSION, user_data_dir
from . import winapi as W

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(HERE, "mcp_server.py")
NAME = "ntfs"


def python_exe():
    exe = sys.executable
    d, b = os.path.split(exe)
    if b.lower() == "pythonw.exe" and os.path.exists(os.path.join(d, "python.exe")):
        return os.path.join(d, "python.exe")
    return exe


def server_entry():
    return {"type": "stdio", "command": python_exe(), "args": ["-I", "-B", SERVER], "env": {}}


def say(msg=""):
    print(msg, flush=True)


# ---- JSON config files ---------------------------------------------------------------------------
def _edit_json(path, fn):
    """Load, change and atomically save a JSON config, keeping a one-time backup of the original."""
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
        data = json.loads(text) if text.strip() else {}
        bak = path + ".before-ntfs-mcp"
        if not os.path.exists(bak):
            with open(bak, "w", encoding="utf-8") as f:
                f.write(text)
    changed = fn(data)
    if changed is False:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".ntfs-mcp.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return True


def claude_code_json():
    return os.path.join(os.path.expanduser("~"), ".claude.json")


def claude_desktop_configs():
    out = []
    appdata = os.environ.get("APPDATA")
    if appdata and os.path.isdir(os.path.join(appdata, "Claude")):
        out.append(os.path.join(appdata, "Claude", "claude_desktop_config.json"))
    local = os.environ.get("LOCALAPPDATA")
    if local:                                    # Microsoft Store (MSIX) build keeps its own copy of AppData
        for d in glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude")):
            out.append(os.path.join(d, "claude_desktop_config.json"))
    return out


def _claude_cli():
    for name in ("claude", "claude.cmd", "claude.exe"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def register_claude_code():
    entry = server_entry()
    cli = _claude_cli()
    if cli:
        _run([cli, "mcp", "remove", NAME, "--scope", "user"])
        rc, out = _run([cli, "mcp", "add", "--scope", "user", NAME, "--", entry["command"]] + entry["args"])
        if rc == 0:
            return "Claude Code: registered with `claude mcp add` (user scope, all projects)"
        say("  (claude CLI could not register it: %s; editing ~/.claude.json instead)" % out.strip()[:200])

    def put(d):
        d.setdefault("mcpServers", {})[NAME] = entry
    _edit_json(claude_code_json(), put)
    return "Claude Code: registered in %s" % claude_code_json()


def register_claude_desktop():
    done = []
    entry = {k: v for k, v in server_entry().items() if k in ("command", "args")}
    for path in claude_desktop_configs():
        def put(d):
            d.setdefault("mcpServers", {})[NAME] = entry
        try:
            _edit_json(path, put)
            done.append("Claude Desktop: registered in %s (restart Claude Desktop to load it)" % path)
        except (OSError, ValueError) as e:
            done.append("Claude Desktop: could not edit %s (%s)" % (path, e))
    return done


def unregister():
    out = []
    cli = _claude_cli()
    if cli:
        rc, _ = _run([cli, "mcp", "remove", NAME, "--scope", "user"])
        if rc == 0:
            out.append("Claude Code: removed (claude CLI)")
    for path in [claude_code_json()] + claude_desktop_configs():
        if not os.path.exists(path):
            continue

        def drop(d):
            if NAME in (d.get("mcpServers") or {}):
                del d["mcpServers"][NAME]
                return True
            return False
        try:
            if _edit_json(path, drop):
                out.append("removed from %s" % path)
        except (OSError, ValueError) as e:
            out.append("could not edit %s (%s)" % (path, e))
    return out


# ---- per-user indexer: autostart, start, stop ----------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _cmdline(args):
    return subprocess.list2cmdline(args)


def set_autostart(on):
    import winreg
    from .client import user_indexer_command
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if on:
            winreg.SetValueEx(k, RUN_KEY_NAME, 0, winreg.REG_SZ, _cmdline(user_indexer_command()))
        else:
            try:
                winreg.DeleteValue(k, RUN_KEY_NAME)
            except FileNotFoundError:
                pass


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return bool(winreg.QueryValueEx(k, RUN_KEY_NAME)[0])
    except OSError:
        return False


def stop_user_indexer():
    from . import user_pipe_name
    from .pipe import ServiceUnavailable, request
    me = W.process_sid()
    try:
        request(user_pipe_name(me), {"op": "shutdown"}, timeout=10, owner_sids={me})
        return True
    except (ServiceUnavailable, OSError, ValueError):
        return False


def service_state():
    from .client import service_state as st
    return st()


# ---- commands ------------------------------------------------------------------------------------
def install(desktop=True, autostart=True):
    say("ntfs-mcp %s: setting up for this Windows account" % VERSION)
    svc = service_state()
    if svc == "running":
        say("- system service %s is running: every file on every NTFS drive is indexed" % SERVICE_NAME)
        if autostart_enabled():
            set_autostart(False)
        if stop_user_indexer():
            say("- per-user indexer stopped (the service replaces it)")
    else:
        say("- no system service: using the per-user indexer (no admin rights needed; indexes what you can open)")
        if autostart:
            set_autostart(True)
            say("- the indexer starts automatically when you sign in")
        from .client import start_user_indexer
        err = start_user_indexer()
        say("- indexer started in the background" if err is None else "- could not start the indexer now: %s" % err)
    say("- " + register_claude_code())
    if desktop:
        for line in register_claude_desktop():
            say("- " + line)
    say("")
    say("Done. Restart Claude Code (or open a new session) and ask it to find a file.")
    return 0


def uninstall():
    from .client import user_indexer_command  # noqa: F401  (import check)
    set_autostart(False)
    if stop_user_indexer():
        say("- per-user indexer stopped")
    for line in unregister():
        say("- " + line)
    d = user_data_dir()
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        say("- removed %s" % d)
    say("Done. (The system service, if installed, is removed by uninstall.ps1 run as administrator.)")
    return 0


def doctor():
    ok = True
    say("ntfs-mcp %s doctor" % VERSION)
    say("  Python      %s (%s)" % (sys.version.split()[0], python_exe()))
    if sys.version_info < (3, 9):
        say("  PROBLEM     Python 3.9 or newer is needed")
        ok = False
    say("  Windows     %s, admin rights: %s" % (sys.getwindowsversion().build, "yes" if W.is_admin() else "no"))
    svc = service_state()
    say("  Service     %s" % ("not installed (fine: the per-user indexer is used)" if svc is None else svc))
    say("  Autostart   %s" % ("on" if autostart_enabled() else "off"))
    from .client import Client, Unavailable
    c = Client()
    t0 = time.time()
    try:
        st = c.call({"op": "status"}, wait=False)
        say("  Index       reached via %s in %.1f s" % (c.describe()["route"], time.time() - t0))
        if st.get("backend"):
            say("              backend %s: %s" % (st.get("backend"), st.get("scope")))
        if st.get("version") and st.get("version") != VERSION:
            say("  note        the index runs version %s, this copy is %s: rerun install.ps1 to update it"
                % (st.get("version"), VERSION))
        for v in st.get("volumes", []):
            line = "              %-4s %-10s %s" % (v.get("volume"), v.get("entries", ""), v.get("state"))
            if v.get("error"):
                line += "  (%s)" % v["error"]
            say(line)
        r = c.call({"op": "search", "query": "*.exe", "limit": 1, "fields": ["path"]}, wait=True)
        if r.get("building"):
            say("  Search      the first build is still running; try --doctor again in a minute")
        elif r.get("error"):
            say("  PROBLEM     search failed: %s" % r["error"])
            ok = False
        else:
            say("  Search      ok: %d .exe files found in %s ms" % (r.get("total", 0), r.get("ms")))
    except Unavailable as e:
        say("  PROBLEM     no index reachable: %s" % e)
        ok = False
    for n in c.notes:
        say("  note        %s" % n)
    reg = []
    p = claude_code_json()
    try:
        with open(p, encoding="utf-8-sig") as f:
            if NAME in (json.load(f).get("mcpServers") or {}):
                reg.append("Claude Code")
    except (OSError, ValueError):
        pass
    for p in claude_desktop_configs():
        try:
            with open(p, encoding="utf-8-sig") as f:
                if NAME in (json.load(f).get("mcpServers") or {}):
                    reg.append("Claude Desktop")
        except (OSError, ValueError):
            pass
    reg = list(dict.fromkeys(reg))
    say("  Registered  %s" % (", ".join(reg) if reg else "not found in ~/.claude.json (it may be in a project "
                                                         ".mcp.json); run install.ps1 or --install"))
    say("")
    say("All good." if ok else "Something is wrong: see PROBLEM lines above. Reinstalling with install.ps1 fixes most cases.")
    return 0 if ok else 1
