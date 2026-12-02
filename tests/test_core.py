"""Unit tests that need no admin rights and no running indexer:  python -I -B -m unittest discover -s tests"""
import os
import shutil
import sys
import tempfile
import unittest
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ntfsindex import fileops as F  # noqa: E402
from ntfsindex import query as Q  # noqa: E402
from ntfsindex import usn as U  # noqa: E402
from ntfsindex.index import DIR, Index, VolumeIndex, scan_tree  # noqa: E402


class QueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="ntfsmcp-q-")
        files = {"src\\main.py": 100, "src\\util.py": 5000, "src\\node_modules\\x.js": 10, "docs\\Read Me.md": 2000,
                 "img\\IMG_0001.jpg": 3 << 20, "img\\IMG_0002.JPEG": 10, "empty\\": 0, "a (1).txt": 1}
        for rel, size in files.items():
            p = os.path.join(cls.root, rel)
            if rel.endswith("\\"):
                os.makedirs(p, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"x" * size)
        d = scan_tree(cls.root)
        cls.v = VolumeIndex(cls.root[0], "scan", d, prefix=os.path.normpath(cls.root))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def names(self, q):
        r = Q.search([self.v], q, limit=100, fields=["name"])
        return sorted(x["name"] for x in r["results"])

    def test_basic(self):
        self.assertEqual(self.names("*.py"), ["main.py", "util.py"])
        self.assertEqual(self.names("ext:py;js"), ["main.py", "util.py", "x.js"])
        self.assertEqual(self.names("util | main"), ["main.py", "util.py"])
        self.assertEqual(self.names("*.py !util"), ["main.py"])
        self.assertEqual(self.names("size:>1kb file:"), ["IMG_0001.jpg", "Read Me.md", "util.py"])
        self.assertEqual(self.names("size:huge"), [])
        self.assertEqual(self.names('"read me"'), ["Read Me.md"])
        self.assertEqual(self.names("regex:^img_\\d+\\.jpe?g$"), ["IMG_0001.jpg", "IMG_0002.JPEG"])
        self.assertEqual(self.names("case:IMG_0002.JPEG"), ["IMG_0002.JPEG"])
        self.assertEqual(self.names("folder:src"), ["src"])
        self.assertEqual(self.names("empty:"), ["empty"])
        self.assertEqual(self.names("\\node_modules\\"), ["x.js"])
        self.assertEqual(self.names('parent:"%s"' % os.path.join(self.root, "src")), ["main.py", "node_modules", "util.py"])
        self.assertEqual(self.names('infolder:"%s" file:' % os.path.join(self.root, "src")), ["main.py", "util.py", "x.js"])
        self.assertEqual(self.names("a (1)"), ["a (1).txt"])   # parentheses group: "a" AND "1"
        self.assertEqual(self.names("main (util | x)"), [])
        self.assertEqual(self.names('"a (1).txt"'), ["a (1).txt"])
        self.assertEqual(self.names("dm:today *.py"), ["main.py", "util.py"])

    def test_sort_and_page(self):
        r = Q.search([self.v], "file:", sort="size", desc=True, limit=2, fields=["name", "size"])
        self.assertEqual([x["name"] for x in r["results"]], ["IMG_0001.jpg", "util.py"])
        self.assertEqual(r["total"], 7)
        r2 = Q.search([self.v], "file:", sort="size", desc=True, offset=2, limit=1, fields=["name"])
        self.assertEqual(r2["results"][0]["name"], "Read Me.md")

    def test_bad_queries(self):
        for q in ("size:>abc", "regex:([", "dm:notadate", "attrib:Z"):
            with self.assertRaises(Q.QueryError):
                Q.compile_query(q)


def _vol():
    n = 64
    from array import array
    d = {"names": [None] * n, "parent": array("Q", bytes(8 * n)), "seq": array("H", bytes(2 * n)),
         "attr": array("I", bytes(4 * n)), "size": array("q", [-1]) * n, "mtime": array("q", bytes(8 * n)),
         "ctime": array("q", bytes(8 * n)), "root": 5}
    d["names"][5], d["parent"][5], d["attr"][5] = "", 5, DIR
    d["names"][20], d["parent"][20], d["attr"][20], d["seq"][20] = "dir", 5, DIR, 1
    d["names"][21], d["parent"][21], d["seq"][21] = "old.txt", 20, 1
    return VolumeIndex("Z", "user", d)


def frn(s, seq=1):
    return (seq << 48) | s


class JournalTests(unittest.TestCase):
    def test_unprivileged_records(self):
        v = _vol()
        ev = deque()
        recs = [(frn(30), frn(20), U.R_CREATE | U.R_CLOSE, 0x20, "", 1, 0),          # new file, name unknown
                (frn(21), frn(20), U.R_DATA | U.R_CLOSE, 0x20, "", 2, 0),            # known file changed
                (frn(31), frn(20), U.R_CREATE | U.R_CLOSE, 0x20, "", 3, 0)]          # not visible to us
        self.assertEqual(v.names_needed(recs), [frn(30), frn(31)])
        v.apply_usn(recs, ev, {frn(30): "new.txt"})
        self.assertEqual(v.names[30], "new.txt")
        self.assertEqual(v.names[21], "old.txt")
        self.assertIsNone(v.names[31])
        self.assertEqual(v.fullpath(30), "Z:\\dir\\new.txt")
        v.apply_usn([(frn(21), frn(20), U.R_DELETE | U.R_CLOSE, 0x20, "", 4, 0)], ev)
        self.assertIsNone(v.names[21])
        self.assertEqual(ev[-1][4], "old.txt")                                      # delete event keeps the name

    def test_rename_moves(self):
        v = _vol()
        v.build_kids()
        ev = deque()
        v.apply_usn([(frn(21), frn(20), U.R_RENAME_OLD, 0x20, "", 1, 0),
                     (frn(21), frn(5), U.R_RENAME_NEW | U.R_CLOSE, 0x20, "", 2, 0)], ev, {frn(21): "moved.txt"})
        self.assertEqual(v.fullpath(21), "Z:\\moved.txt")
        self.assertIn(21, v.children(5))
        self.assertNotIn(21, v.children(20))

    def test_ready_during_rescan(self):
        ix = Index()
        v = _vol()
        ix.add(v)
        ix.state["Z:\\"] = "rescanning (old index still served, 5 entries so far)"
        self.assertEqual(ix.ready(), [v])
        ix.state["Y:\\"] = "scanning"
        self.assertEqual(ix.building(), ["Y:\\"])


class FileOpsTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ntfsmcp-f-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_targets_trailing_slash(self):
        a = os.path.join(self.d, "a.txt")
        t = F._targets([a], os.path.join(self.d, "new") + "\\")
        self.assertEqual(t[0][1], os.path.join(self.d, "new", "a.txt"))
        t = F._targets([a], os.path.join(self.d, "b.txt"))
        self.assertEqual(t[0][1], os.path.join(self.d, "b.txt"))

    def test_safe_member(self):
        F._safe_member(self.d, "x/y.txt")
        with self.assertRaises(F.ToolError):
            F._safe_member(self.d, "../" + os.path.basename(self.d) + "2/evil.txt")
        with self.assertRaises(F.ToolError):
            F._safe_member(self.d, "../../evil.txt")

    def test_encodings(self):
        self.assertEqual(F.encode("hi", "utf-16", False)[:2], b"\xff\xfe")
        self.assertEqual(F.encode("hi", "utf-8-sig", False)[:3], b"\xef\xbb\xbf")
        self.assertEqual(F.encode("hi", "utf-8", False), b"hi")
        with self.assertRaises(F.ToolError):
            F.encode("hi", "no-such-codec", False)

    def test_guards(self):
        for p in ("C:\\", os.environ.get("SystemRoot", "C:\\Windows") + "\\System32", os.path.expanduser("~")):
            with self.assertRaises(F.ToolError):
                F.guard(p, "delete")
        F.guard(os.path.join(self.d, "x"), "delete")


if __name__ == "__main__":
    unittest.main()
