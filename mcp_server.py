"""ntfs MCP server (stdio, JSON-RPC 2.0, standard library only).

Index tools talk to the NtfsMcpIndex service over \\\\.\\pipe\\ntfs-mcp; file tools run here, as the user.
Run: python -I -B mcp_server.py
"""
import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ntfsindex import VERSION  # noqa: E402
from ntfsindex.fileops import ToolError  # noqa: E402
from ntfsindex.tools import TOOLS  # noqa: E402

MAX_TEXT = 120_000
INSTRUCTIONS = (
    "Local NTFS file index + file operations for this Windows PC. `find` searches every file on every NTFS drive "
    "instantly (MFT index in RAM, kept live by the USN journal): use it instead of Glob/dir/Get-ChildItem -Recurse "
    "for locating files anywhere. `recent_changes` shows what changed on disk; `folder_sizes` gives recursive sizes "
    "instantly; `grep`/`replace_in_files` work over folders or find queries. Bulk changes (`batch`, "
    "`replace_in_files`) are dry runs until dry_run=false; `delete` goes to the Recycle Bin unless permanent=true.")

out_lock = threading.Lock()
stdout = sys.stdout.buffer


def send(msg):
    data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace") + b"\n"
    with out_lock:
        stdout.write(data)
        stdout.flush()


def call_tool(name, args):
    t = TOOLS.get(name)
    if t is None:
        return {"content": [{"type": "text", "text": "unknown tool %s" % name}], "isError": True}
    try:
        res = t["fn"](dict(args or {}))
        text = json.dumps(res, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + '... [output truncated at %d chars: narrow the request, lower limit, or page with offset]' % MAX_TEXT
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except (ToolError, OSError, ValueError, KeyError) as e:
        return {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
    except Exception as e:  # noqa: BLE001
        return {"content": [{"type": "text", "text": "%s: %s\n%s" % (type(e).__name__, e, traceback.format_exc(limit=3))}],
                "isError": True}


def handle(msg):
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "ntfs", "version": VERSION}, "instructions": INSTRUCTIONS}
    elif method == "tools/list":
        result = {"tools": [t["def"] for t in TOOLS.values()]}
    elif method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments"))
    elif method == "ping":
        result = {}
    elif mid is None:
        return
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}})
        return
    if mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": result})


def main():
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
            if m.get("method") == "tools/call":
                pool.submit(handle, m)
            else:
                handle(m)
    pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
