"""Live-update test against a running indexer: creates, renames, modifies and deletes files under a temp folder
and checks that find / recent_changes / folder_sizes follow within a few seconds.

Usage: set NTFS_MCP_PIPE=<pipe> and run  python -I -B tests/live_test.py <folder on an indexed NTFS volume>
"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ntfsindex.tools import TOOLS  # noqa: E402


def T(name, **a):
    return TOOLS[name]["fn"](a)


def wait_for(cond, what, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if cond():
                return round(time.time() - t0, 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    raise AssertionError("timed out waiting for: " + what)


def main(base):
    root = os.path.join(base, "ntfsmcp-live-%d" % os.getpid())
    os.makedirs(root)
    q = lambda s: T("find", query=s, scope=root, limit=50)["total"]  # noqa: E731
    try:
        p = os.path.join(root, "alpha_live.txt")
        with open(p, "w") as f:
            f.write("x" * 1234)
        print("create  ", wait_for(lambda: q("alpha_live.txt") == 1, "create"), "s")
        sz = lambda: T("find", query="alpha_live.txt", scope=root, fields=["path", "size"])["results"][0].get("size")  # noqa: E731
        print("size    ", wait_for(lambda: sz() == 1234, "size 1234"), "s")
        os.makedirs(os.path.join(root, "sub"))
        p2 = os.path.join(root, "sub", "beta_live.txt")
        os.rename(p, p2)
        print("rename  ", wait_for(lambda: q("beta_live.txt") == 1 and q("alpha_live.txt") == 0, "rename/move"), "s")
        with open(p2, "a") as f:
            f.write("y" * 766)
        sz2 = lambda: T("find", query="beta_live.txt", scope=root, fields=["path", "size"])["results"][0].get("size")  # noqa: E731
        print("modify  ", wait_for(lambda: sz2() == 2000, "size 2000"), "s")
        fs = lambda: T("folder_sizes", path=root)  # noqa: E731
        print("sizes   ", wait_for(lambda: fs()["bytes"] == 2000 and fs()["files"] == 1, "folder_sizes"), "s")
        os.rename(os.path.join(root, "sub"), os.path.join(root, "sub2"))
        print("dir ren ", wait_for(lambda: T("find", query="beta_live.txt", scope=root)["results"][0]["path"].endswith("sub2\\beta_live.txt"), "dir rename"), "s")
        os.remove(os.path.join(root, "sub2", "beta_live.txt"))
        print("delete  ", wait_for(lambda: q("beta_live.txt") == 0, "delete"), "s")
        rc = lambda: [e["action"] for e in T("recent_changes", minutes=5, contains="ntfsmcp-live-%d" % os.getpid())["results"]]  # noqa: E731
        print("recent  ", wait_for(lambda: "delete" in rc() and "create" in rc(), "recent_changes"), "s", sorted(set(rc())))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("LIVE OK")


if __name__ == "__main__":
    main(sys.argv[1])
