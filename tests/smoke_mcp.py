"""Drive mcp_server.py over stdio and exercise every tool. Usage: python -I -B tests/smoke_mcp.py [pipe] [root]"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = sys.argv[1] if len(sys.argv) > 1 else "ntfs-mcp"
ROOT = sys.argv[2] if len(sys.argv) > 2 else HERE

env = dict(os.environ)
if PIPE != "auto":                  # auto: the real discovery (system service, per-user indexer, in-process)
    env["NTFS_MCP_PIPE"] = PIPE
proc = subprocess.Popen([sys.executable, "-I", "-B", os.path.join(HERE, "mcp_server.py")], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, env=env)
nid = [0]


def rpc(method, params=None):
    nid[0] += 1
    proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": nid[0], "method": method, "params": params or {}}) + "\n").encode())
    proc.stdin.flush()
    while True:
        msg = json.loads(proc.stdout.readline())
        if msg.get("id") == nid[0]:
            return msg


fails = []


def call(tool, **args):
    t0 = time.perf_counter()
    r = rpc("tools/call", {"name": tool, "arguments": args})["result"]
    ms = (time.perf_counter() - t0) * 1000
    text = r["content"][0]["text"]
    ok = not r["isError"]
    print("%-4s %-17s %7.1f ms  %s" % ("ok" if ok else "ERR", tool, ms, text[:160].replace("\n", " ")))
    if not ok:
        fails.append((tool, text))
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def check(what, cond):
    print("%-4s %s" % ("ok" if cond else "ERR", what))
    if not cond:
        fails.append(("check", what))


init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}})
assert init["result"]["serverInfo"]["name"] == "ntfs"
tools = rpc("tools/list")["result"]["tools"]
print("tools:", len(tools))
# protocol robustness: junk must not kill the server
proc.stdin.write(b'not json\n[1, "x"]\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
proc.stdin.flush()
for _ in range(2):
    json.loads(proc.stdout.readline())
check("server survives malformed input", rpc("ping").get("result") == {})
check("unknown method -> error", "error" in rpc("no/such"))
r = rpc("tools/call", {"name": "find", "arguments": "oops"})["result"]
check("non-object arguments -> tool error", r["isError"])

call("index_status")
r = call("find", query="*.py", scope=ROOT, limit=5)
call("find", query="ext:py size:>1kb", sort="size", descending=True, limit=3)
call("find", query="mft", limit=3, fields=["path", "name", "type", "size", "modified", "created", "attrs"])
call("find", query="folder:ntfsindex", limit=3)
call("find", query="regex:^(mft|usn)\\.py$", limit=5)
call("find", query="dm:last7days file:", limit=0)
call("find", query='"%s"' % ROOT + "\\", limit=2)
call("folder_sizes", path=ROOT, depth=1, limit=5)

work = tempfile.mkdtemp(prefix="ntfs-mcp-smoke-", dir=os.environ.get("TEMP"))
a = os.path.join(work, "a.txt")
call("write_file", path=a, content="hello\nworld\nhello again\n")
call("read_file", path=a, numbered=True)
call("edit_file", path=a, edits=[{"old": "world", "new": "there"}])
call("edit_file", path=a, edits=[{"old": "hello", "new": "bye", "all": True}], dry_run=True)
call("write_file", path=a, content="tail line\n", mode="append")
call("read_file", path=a, tail=2)
call("read_file", path=a, mode="hex", byte_length=16)
call("make_dir", paths=[os.path.join(work, "sub", "deep")])
call("copy", sources=[a], dest=os.path.join(work, "sub") + "\\")
call("copy", sources=[a], dest=os.path.join(work, "sub"), overwrite="rename")
call("move", sources=[os.path.join(work, "sub", "a (1).txt")], dest=os.path.join(work, "b.txt"))
# regressions fixed in 1.1.0
call("copy", sources=[a], dest=os.path.join(work, "newdir") + "\\")
check("copy to 'missing\\' creates a folder", os.path.isfile(os.path.join(work, "newdir", "a.txt")))
call("move", sources=[os.path.join(work, "newdir", "a.txt")], dest=os.path.join(work, "newdir", "A.TXT"))
check("case-only rename", "A.TXT" in os.listdir(os.path.join(work, "newdir")))
r = call("copy", sources=[os.path.join(work, "newdir")], dest=os.path.join(work, "newdir", "inner"))
check("copy folder into itself refused", r and "error" in r["results"][0])
u16 = os.path.join(work, "u16.txt")
call("write_file", path=u16, content="hi", encoding="utf-16")
check("utf-16 gets a BOM", open(u16, "rb").read()[:2] == b"\xff\xfe")
call("make_dir", paths=[os.path.join(work, "bm", "inner")])
call("write_file", path=os.path.join(work, "bm", "inner", "f.txt"), content="x")
r = call("batch", action="move", paths=[os.path.join(work, "bm"), os.path.join(work, "bm", "inner", "f.txt")],
         dest=os.path.join(work, "bm-dest"), dry_run=False)
check("batch: folder + its own child moves once, into a new folder",
      r and r["count"] == 1 and os.path.isfile(os.path.join(work, "bm-dest", "bm", "inner", "f.txt")))
call("list_dir", path=work, depth=3)
call("list_dir", path=work, depth=3, format="tree")
call("stat", paths=[a, work], owner=True)
call("hash", paths=[a], algorithms=["md5", "sha256", "crc32"])
call("compare", left=a, right=os.path.join(work, "b.txt"))
call("compare", left=work, right=os.path.join(work, "sub"))
call("grep", pattern="hello", paths=[work], context=1)
call("grep", pattern="def ", paths=[os.path.join(HERE, "ntfsindex")], include=["*.py"], output="count")
call("replace_in_files", pattern="there", replacement="THERE", paths=[work])
call("replace_in_files", pattern="there", replacement="THERE", paths=[work], dry_run=False)
call("archive", action="create", archive=os.path.join(work, "x.zip"), sources=[os.path.join(work, "sub")])
call("archive", action="list", archive=os.path.join(work, "x.zip"))
call("archive", action="extract", archive=os.path.join(work, "x.zip"), dest=os.path.join(work, "unz"))
call("link", action="hardlink", path=os.path.join(work, "hard.txt"), target=a)
call("link", action="junction", path=os.path.join(work, "j"), target=os.path.join(work, "sub"))
call("link", action="read", path=os.path.join(work, "j"))
call("link", action="shortcut", path=os.path.join(work, "s.lnk"), target=a)
call("link", action="read", path=os.path.join(work, "s.lnk"))
call("set_attributes", paths=[a], hidden=True, modified="2020-01-02T03:04:05", created="2019-01-01T00:00:00")
call("stat", paths=[a])
call("set_attributes", paths=[a], hidden=False)
call("streams", action="write", path=a, name="note", content="secret stream")
call("streams", action="list", path=a)
call("streams", action="read", path=a, name="note")
call("streams", action="delete", path=a, name="note")
call("permissions", action="view", path=a)
call("locks", paths=[a])
call("disk_info")
call("convert", paths=[os.path.join(work, "b.txt")], newline="crlf", bom=True)
call("batch", action="rename", paths=[os.path.join(work, "b.txt"), os.path.join(work, "hard.txt")],
     pattern=r"^(\w+)\.txt$", replacement=r"file_{n:02}_\1.txt")
call("batch", action="rename", paths=[os.path.join(work, "b.txt")], pattern="b", replacement="c", regex=False, dry_run=False)
call("delete", paths=["C:\\Windows\\System32"], dry_run=True)
call("delete", paths=[os.path.join(work, "c.txt")])
call("duplicates", scope=ROOT, min_size=1, by="size", limit=3)
call("recent_changes", minutes=10, limit=5)
call("delete", paths=[work], permanent=True)
proc.stdin.close()
proc.wait(10)
expected_errors = {"delete"}   # the Windows folder guard must refuse
real = [f for f in fails if not (f[0] == "delete" and "Windows folder" in f[1])]
print("\nFAILED:" if real else "\nALL OK", *["\n  %s: %s" % f for f in real])
sys.exit(1 if real else 0)
