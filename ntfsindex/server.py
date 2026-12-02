"""ntfs MCP server (stdio, JSON-RPC 2.0, standard library only).

Index tools talk to the index (system service, per-user indexer, or in-process; see client.py); file tools run
here, as the user. stdout carries only MCP protocol messages; nothing else is printed while serving.

  ntfs-mcp                    run as an MCP stdio server (what Claude starts)
  ntfs-mcp --read-only        same, but only tools that never change files (or set NTFS_MCP_READ_ONLY=1)
  ntfs-mcp --doctor           check the installation and explain problems
  ntfs-mcp --install          register with Claude Code / Claude Desktop, start the per-user indexer at sign-in
  ntfs-mcp --uninstall        undo --install
  ntfs-mcp --start | --stop   start / stop this account's background indexer
  ntfs-mcp --version

From a copy of the code, `python -I -B mcp_server.py ...` is the same command.
"""
import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import VERSION

MAX_TEXT = 120_000
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "Local file index + file operations for this Windows PC. `find` searches every file on the NTFS drives "
    "instantly (index in RAM, kept live by the NTFS change journal): use it instead of Glob, dir /s or "
    "Get-ChildItem -Recurse for locating files anywhere. `recent_changes` shows what changed on disk; `folder_sizes` "
    "gives recursive sizes instantly; `grep`/`replace_in_files` work over folders or find queries. Bulk changes "
    "(`batch`, `replace_in_files`) are dry runs until dry_run=false; `delete` goes to the Recycle Bin unless "
    "permanent=true. If index tools fail, call `index_status`.")
READ_ONLY_NOTE = " This server runs read-only: tools that change files are not available."

out_lock = threading.Lock()
read_only = False


def send(msg):
    data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", "replace") + b"\n"
    with out_lock:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


_tools = None


def tools():
    global _tools
    if _tools is None:
        from .tools import TOOLS
        _tools = {k: v for k, v in TOOLS.items()
                  if not read_only or v["def"]["annotations"].get("readOnlyHint")}
    return _tools


def call_tool(name, args):
    from .fileops import ToolError
    t = tools().get(name)
    if t is None:
        return {"content": [{"type": "text", "text": "unknown tool %s" % name}], "isError": True}
    if args is not None and not isinstance(args, dict):
        return {"content": [{"type": "text", "text": "arguments must be an object"}], "isError": True}
    try:
        res = t["fn"](dict(args or {}))
        text = json.dumps(res, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + '... [output truncated at %d chars: narrow the request, lower limit, or page with offset]' % MAX_TEXT
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except (ToolError, OSError, ValueError, KeyError, TypeError) as e:
        return {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
    except Exception as e:  # noqa: BLE001
        return {"content": [{"type": "text", "text": "%s: %s\n%s" % (type(e).__name__, e, traceback.format_exc(limit=3))}],
                "isError": True}


def handle(msg):
    if not isinstance(msg, dict):
        send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        return
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            result = {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "ntfs", "version": VERSION},
                      "instructions": INSTRUCTIONS + (READ_ONLY_NOTE if read_only else "")}
        elif method == "tools/list":
            result = {"tools": [t["def"] for t in tools().values()]}
        elif method == "tools/call":
            result = call_tool(params.get("name"), params.get("arguments"))
        elif method == "ping":
            result = {}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif mid is None:
            return                                   # notification
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}})
            return
    except Exception as e:  # noqa: BLE001
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "%s: %s" % (type(e).__name__, e)}})
        return
    if mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": result})


def warm_up():
    """Find (or start) the index in the background, so the first find call does not wait for it."""
    try:
        from .tools import CLIENT
        CLIENT.call({"op": "ping"}, timeout=30, wait=False)
    except Exception:  # noqa: BLE001
        pass


def serve():
    try:
        sys.stdin.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    threading.Thread(target=warm_up, daemon=True).start()
    pool = ThreadPoolExecutor(8)
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            if isinstance(m, dict) and m.get("method") == "tools/call":
                pool.submit(handle, m)
            else:
                handle(m)
    pool.shutdown(wait=True)
    return 0


def main(argv=None):
    global read_only
    if argv is None:
        argv = sys.argv[1:]
    if os.name != "nt":
        sys.stderr.write("ntfs-mcp runs on Windows only (it reads NTFS drives through Windows APIs)\n")
        return 1
    flags = [a.lower() for a in argv]
    read_only = ("--read-only" in flags or
                 os.environ.get("NTFS_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes", "on"))
    cmds = [a.lstrip("-") for a in flags if a not in ("--read-only",)]
    if not cmds:
        return serve()
    cmd = cmds[0]
    if cmd in ("version", "v"):
        print(VERSION)
        return 0
    from . import setup
    if cmd in ("doctor", "selftest", "check"):
        return setup.doctor()
    if cmd == "install":
        return setup.install(desktop="--no-desktop" not in flags, autostart="--no-autostart" not in flags,
                             read_only=read_only)
    if cmd == "uninstall":
        return setup.uninstall()
    if cmd == "stop":
        print("per-user indexer stopped" if setup.stop_user_indexer() else "no per-user indexer was running")
        return 0
    if cmd == "start":
        from .client import start_user_indexer
        err = start_user_indexer()
        print("per-user indexer started" if err is None else "could not start it: %s" % err)
        return 0 if err is None else 1
    print(__doc__)
    return 2


def console_main():
    """Entry point of the `ntfs-mcp` command installed by pip / uv."""
    sys.exit(main())


if __name__ == "__main__":
    console_main()
