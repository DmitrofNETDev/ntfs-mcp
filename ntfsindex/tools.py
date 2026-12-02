"""MCP tool definitions: index tools (via the service pipe) and file tools (local, user context)."""
import os
import re

from . import fileops as F
from .client import Client, Unavailable

CLIENT = Client()
TOOLS = {}


def tool(name, description, props, required=(), read_only=False, destructive=False):
    def deco(fn):
        TOOLS[name] = {"fn": fn, "def": {
            "name": name, "description": description,
            "inputSchema": {"type": "object", "properties": props, "required": list(required), "additionalProperties": False},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive, "openWorldHint": False}}}
        return fn
    return deco


S = lambda d, **k: dict(type="string", description=d, **k)            # noqa: E731
I = lambda d, **k: dict(type="integer", description=d, **k)           # noqa: E731
B = lambda d, **k: dict(type="boolean", description=d, **k)           # noqa: E731
A = lambda d, item=None, **k: dict(type="array", items=item or {"type": "string"}, description=d, **k)  # noqa: E731

SERVICE_DOWN = ("The file index is not reachable (%s). Run `ntfs-mcp --doctor` (or `python mcp_server.py --doctor` "
                "in the ntfs-mcp folder) for a diagnosis, or reinstall with install.ps1. File tools (read, write, list_dir, grep on folders...) "
                "still work without the index.")


def _building_message(r):
    st = (r.get("status") or {}).get("volumes") or []
    parts = ["%s %s" % (x.get("volume"), x.get("state")) for x in st]
    return ("The file index is still being built for the first time (%s). This takes from a few seconds to a few "
            "minutes once; later starts load a snapshot instantly. Try again shortly, or use list_dir/grep with a "
            "folder meanwhile." % ("; ".join(parts) or "starting"))


def svc(op, _wait=True, **args):
    payload = dict(op=op, **{k: v for k, v in args.items() if v is not None})
    try:
        r = CLIENT.call(payload, wait=_wait)
    except Unavailable as e:
        raise F.ToolError(SERVICE_DOWN % e)
    if isinstance(r, dict) and r.get("building"):
        raise F.ToolError(_building_message(r))
    if isinstance(r, dict) and r.get("error"):
        raise F.ToolError(r["error"])
    return r


def _q(s):
    return '"%s"' % s.replace('"', "") if re.search(r'[\s|()!]', s) else s


def _list(v):
    if v is None:
        return []
    if isinstance(v, str):
        return [x for x in re.split(r"[;,\s]+", v) if x]
    return [str(x) for x in v]


def _int(v, default):
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        raise F.ToolError("expected a whole number, got %r" % (v,))


def build_query(a):
    parts = [a.get("query") or ""]
    if a.get("scope"):
        parts.append('infolder:"%s"' % F.P(a["scope"]))
    if a.get("type") in ("file", "folder"):
        parts.append(a["type"] + ":")
    exts = _list(a.get("ext"))
    if exts:
        parts.append("ext:" + ";".join(x.lstrip(".") for x in exts))
    if a.get("min_size") is not None:
        parts.append("size:>=%d" % _int(a["min_size"], 0))
    if a.get("max_size") is not None:
        parts.append("size:<=%d" % _int(a["max_size"], 0))
    if a.get("modified_after"):
        parts.append("dm:>=" + _q(str(a["modified_after"])))
    if a.get("modified_before"):
        parts.append("dm:<" + _q(str(a["modified_before"])))
    return " ".join(p for p in parts if p).strip()


def index_files(query, limit=200000):
    r = svc("search", query=query, limit=limit, fields=["path"], sort="path")
    return [x["path"] for x in r["results"] if not x["path"].endswith("\\")]


def select_files(paths=None, query=None, include=None, exclude=None, skip_dirs=True):
    """Files for content tools: from a query, or from paths (folders listed through the index when it is up)."""
    include = include or []
    exclude = exclude or []
    out = []
    if query:
        out += index_files(query + " file:")
    for p in paths or []:
        p = F.P(p)
        if os.path.isfile(p):
            out.append(p)
            continue
        files = None
        try:
            # Big trees come from the index (instant); small ones are walked so files written in the
            # last second (before the journal poll) are not missed.
            if svc("folder_sizes", _wait=False, path=p, depth=1, limit=0)["files"] > 20000:
                q = 'infolder:"%s" file:' % p
                if include:
                    q += " " + "|".join(_q(g) for g in include)
                files = index_files(q)
                if skip_dirs:
                    files = [f for f in files if not any(part.lower() in F.SKIP_DIRS for part in f[len(p):].split("\\")[:-1])]
        except F.ToolError:
            files = None
        if files is None:
            files = list(F.walk_files([p], include, (), skip_dirs))
        out += files
    import fnmatch
    if include:
        out = [f for f in out if any(fnmatch.fnmatch(os.path.basename(f).lower(), g.lower()) for g in include)]
    if exclude:
        out = [f for f in out if not any(fnmatch.fnmatch(os.path.basename(f).lower(), g.lower()) for g in exclude)]
    return list(dict.fromkeys(out))


# ================================ index tools ===================================================
QUERY_HELP = (
    "Everything-style syntax: space = AND, | = OR, ! = NOT, ( ) groups, \"quotes\" for spaces. "
    "Plain words match anywhere in the file name (case-insensitive); *.py or a?c = whole-name wildcard; "
    "a term with a backslash matches the full path (\\src\\); a path like D:\\AI\\ means 'under this folder'. "
    "Functions: ext:py;ts  size:>10mb size:1mb..1gb size:empty|tiny|small|medium|large|huge|gigantic  "
    "dm:today dm:yesterday dm:last2hours dm:last7days dm:thisweek dm:>2026-11-01 dm:2026-11 dm:2026-01-01..2026-02-01 "
    "(dc: = created)  infolder:\"C:\\path\" (recursive)  parent:\"C:\\path\" (direct children)  drive:D  "
    "file: folder: (type, also as prefix: folder:node_modules)  attrib:H (R H S A C E L I)  len:>200  empty: (empty folder). "
    "Modifiers before a term: case: regex: ww: (whole word) path: wfn: (whole file name) startwith: endwith:. "
    "Examples: `*.gguf size:>1gb`, `ext:py infolder:D:\\Dev dm:last24hours`, `folder:node_modules !\\node_modules\\node_modules`, "
    "`regex:^IMG_\\d{4}\\.jpe?g$ dm:2026`.")


@tool("find",
      "Instant search of every file and folder on all NTFS drives (in-memory MFT index, live-updated from the USN "
      "journal). Use this INSTEAD of Glob, dir /s, Get-ChildItem -Recurse or find for locating files anywhere on the "
      "machine. " + QUERY_HELP + " Structured fields (scope, ext, type, sizes, dates) are ANDed with query. "
      "Returns total matches plus a page of results; folders end with a backslash.",
      {"query": S("Search expression (see description). Empty = everything (use with filters)."),
       "scope": S("Only under this folder (recursive)."), "type": S("file or folder", enum=["file", "folder"]),
       "ext": A("Extensions, e.g. [\"py\",\"ts\"]"), "min_size": I("Bytes"), "max_size": I("Bytes"),
       "modified_after": S("ISO date/time or today/last7days..."), "modified_before": S("ISO date/time"),
       "drive": S("Single drive letter to search"),
       "sort": S("name|path|size|modified|created|ext", enum=["name", "path", "size", "modified", "created", "ext"]),
       "descending": B("Sort descending (default false; true is useful for size/modified)"),
       "offset": I("Skip this many results"), "limit": I("Max results (default 100, max 10000; 0 = count only)"),
       "fields": A("Fields per result from path,name,type,size,modified,created,attrs (default path,size,modified)")},
      read_only=True)
def t_find(a):
    q = build_query(a)
    return svc("search", query=q, sort={"modified": "dm", "created": "dc"}.get(a.get("sort"), a.get("sort") or "name"),
               desc=bool(a.get("descending", False)), offset=max(0, _int(a.get("offset"), 0)),
               limit=max(0, min(_int(a.get("limit"), 100), 10000)), fields=_list(a.get("fields")) or None,
               drive=a.get("drive")) | {"query": q}


@tool("index_status", "Health of the file index: how it is reached (system service / per-user indexer / in-process), "
      "volumes, entry counts, backend (mft = every file, user = files this account can list), journal position, "
      "memory use. Call it if find errors or results look stale.", {}, read_only=True)
def t_status(a):
    try:
        r = CLIENT.call({"op": "status"}, wait=False)
    except Unavailable as e:
        raise F.ToolError(SERVICE_DOWN % e)
    if isinstance(r, dict):
        r["connection"] = CLIENT.describe()
        if CLIENT.notes:
            r["notes"] = CLIENT.notes[-5:]
    return r


@tool("recent_changes",
      "What changed on disk recently, from the NTFS USN journal (creates, deletes, renames, modifications), newest "
      "first, including files that no longer exist. Use it to see what a build/installer/app just wrote or deleted, "
      "or poll with the returned cursor to watch for changes.",
      {"minutes": dict(type="number", description="Look back this many minutes (default 60)"),
       "cursor": S("Cursor from a previous call: only events after it"),
       "actions": A("Filter: create, delete, rename, modify, meta"),
       "contains": S("Only paths containing this text (case-insensitive)"), "drive": S("Drive letter"),
       "limit": I("Max events (default 200)")}, read_only=True)
def t_recent(a):
    if "actions" in a:
        a["actions"] = _list(a["actions"])
    return svc("recent", **a)


@tool("folder_sizes",
      "Recursive size, file count and folder count of a folder and its subfolders, computed from the index in "
      "seconds (no disk walk). Use for 'what is taking space', disk cleanup, or the size of any folder.",
      {"path": S("Folder, e.g. C:\\Users or D:\\"), "depth": I("Levels of subfolders to list (default 1)"),
       "limit": I("Max subfolders listed, biggest first (default 50)")}, required=["path"], read_only=True)
def t_folder_sizes(a):
    return svc("folder_sizes", path=F.P(a["path"]), depth=a.get("depth", 1), limit=a.get("limit", 50))


@tool("duplicates",
      "Find duplicate files. by=content (default): same size from the index, then a partial hash and a full SHA-256 "
      "to confirm. by=name or by=size: groups from the index only. Biggest wasted space first.",
      {"query": S("Restrict with a find query, e.g. ext:jpg"), "scope": S("Folder to search under"),
       "by": S("content|name|size", enum=["content", "name", "size"]),
       "min_size": I("Ignore files smaller than this (bytes, default 1048576)"),
       "limit": I("Max groups (default 30)")}, read_only=True)
def t_duplicates(a):
    q = build_query({"query": a.get("query"), "scope": a.get("scope")})
    by = a.get("by", "content")
    limit = int(a.get("limit", 30))
    min_size = int(a.get("min_size", 1 << 20))
    if by != "content":
        return svc("groups", by=by, query=q, min_size=min_size, limit=limit)
    cand = svc("groups", by="size", query=q, min_size=min_size, limit=max(limit * 20, 200), max_per_group=200)
    groups = []
    for g in cand["groups"]:
        heads = {}
        for p in g["paths"]:
            try:
                heads.setdefault(F.hash_file(p, ("sha1",), limit=65536)["sha1"], []).append(p)
            except OSError:
                pass
        for same_head in heads.values():
            if len(same_head) < 2:
                continue
            full = {}
            for p in same_head:
                try:
                    full.setdefault(F.hash_file(p, ("sha256",))["sha256"], []).append(p)
                except OSError:
                    pass
            for h, ps in full.items():
                if len(ps) > 1:
                    groups.append({"sha256": h, "size": g["size"], "count": len(ps), "wasted_bytes": g["size"] * (len(ps) - 1),
                                   "paths": ps})
        if len(groups) >= limit * 2:
            break
    groups.sort(key=lambda x: x["wasted_bytes"], reverse=True)
    return {"groups": groups[:limit], "wasted_bytes_total": sum(x["wasted_bytes"] for x in groups[:limit]),
            "size_groups_checked": len(cand["groups"])}


@tool("reindex", "Rebuild one drive's index from the MFT (only needed if index_status shows an error). "
      "The old index keeps answering until the new one is ready.", {"drive": S("Drive letter")}, required=["drive"])
def t_reindex(a):
    return svc("reindex", drive=a["drive"])


# ================================ file tools ====================================================
@tool("stat", "Full metadata of files/folders: type, size, size on disk, created/modified/accessed, attributes, "
      "file id, hard-link count, link target, alternate data streams, child counts; folder_size=true adds the "
      "recursive size from the index; owner=true adds the owner.",
      {"paths": A("Absolute paths"), "owner": B("Include owner (slower)"),
       "folder_size": B("For folders: recursive bytes/files from the index")}, required=["paths"], read_only=True)
def t_stat(a):
    fs = (lambda p: svc("folder_sizes", _wait=False, path=p, depth=1, limit=0)) if a.get("folder_size") else None
    return F.stat(a["paths"], owner=a.get("owner", False), folder_size=fs)


@tool("list_dir", "List a folder (optionally recursive to depth N) with size, modified time and type. "
      "For searching across the disk use find instead.",
      {"path": S("Folder"), "pattern": S("Name globs separated by ';', e.g. *.py;*.md"), "depth": I("Default 1"),
       "hidden": B("Include hidden (default true)"), "sort": S("name|size|modified|type"), "descending": B(""),
       "dirs_first": B("Default true"), "limit": I("Default 1000"), "format": S("json|tree", enum=["json", "tree"])},
      required=["path"], read_only=True)
def t_list(a):
    return F.list_dir(a["path"], a.get("pattern"), a.get("depth", 1), a.get("hidden", True), a.get("sort", "name"),
                      a.get("descending", False), a.get("dirs_first", True), a.get("limit", 1000), a.get("format", "json"))


@tool("read_file", "Read a file. Text: auto-detects encoding/BOM, returns a line range (offset/limit) or the last N "
      "lines (tail). Binary: mode=hex or base64 with byte_offset/byte_length.",
      {"path": S("File"), "offset": I("First line, 1-based (default 1)"), "limit": I("Lines (default 2000)"),
       "tail": I("Return the last N lines instead"), "encoding": S("Force an encoding, e.g. cp1251"),
       "mode": S("text|hex|base64", enum=["text", "hex", "base64"]), "byte_offset": I(""), "byte_length": I("Default 65536"),
       "numbered": B("Prefix line numbers")}, required=["path"], read_only=True)
def t_read(a):
    return F.read_file(a["path"], a.get("offset", 1), a.get("limit", 2000), a.get("tail"), a.get("encoding"),
                       a.get("mode", "text"), a.get("byte_offset", 0), a.get("byte_length", 65536), a.get("numbered", False))


@tool("write_file", "Create, overwrite or append to a file. Keeps CRLF if the existing file uses it (newline=keep). "
      "base64=true writes binary content.",
      {"path": S("File"), "content": S("Text, or base64 when base64=true"),
       "mode": S("overwrite|create|append (create fails if it exists)", enum=["overwrite", "create", "append"]),
       "encoding": S("utf-8 (default), utf-8-sig, utf-16, cp1252..."), "bom": B("Write a BOM"),
       "newline": S("keep|lf|crlf", enum=["keep", "lf", "crlf"]), "base64": B(""), "make_parents": B("Default true")},
      required=["path", "content"], destructive=True)
def t_write(a):
    return F.write_file(a["path"], a["content"], a.get("mode", "overwrite"), a.get("encoding", "utf-8"), a.get("bom", False),
                        a.get("newline", "keep"), a.get("base64", False), a.get("make_parents", True))


@tool("edit_file", "Exact text replacement in one file, keeping its encoding, BOM and line endings. Each edit's old "
      "text must occur once unless all=true; regex=true for a regular expression. Returns a unified diff; dry_run "
      "previews.",
      {"path": S("File"), "edits": A("Edits", {"type": "object", "properties": {
          "old": S("Text to find"), "new": S("Replacement"), "all": B("Replace every occurrence"),
          "regex": B("old is a regex; new may use \\1"), "case": B("Regex case-sensitive (default true)")},
          "required": ["old", "new"]}), "dry_run": B("")}, required=["path", "edits"], destructive=True)
def t_edit(a):
    return F.edit_file(a["path"], a["edits"], a.get("dry_run", False))


@tool("make_dir", "Create folders (with parents).", {"paths": A("Folders")}, required=["paths"])
def t_mkdir(a):
    return F.make_dir(a["paths"])


CONFLICT = S("When the destination exists: error (default) | skip | overwrite | rename (adds ' (1)')",
             enum=["error", "skip", "overwrite", "rename"])


@tool("copy", "Copy files or folders (recursive, keeps timestamps). Several sources, or a dest that is an existing "
      "folder or ends with \\, copy INTO dest.",
      {"sources": A("Files/folders"), "dest": S("Target path or folder"), "overwrite": CONFLICT,
       "preserve": B("Keep timestamps/attributes (default true)"), "dry_run": B("")}, required=["sources", "dest"])
def t_copy(a):
    return F.copy(a["sources"], a["dest"], a.get("overwrite", "error"), a.get("preserve", True), a.get("dry_run", False))


@tool("move", "Move or rename files/folders (across drives too). Several sources, or a dest folder, move INTO dest.",
      {"sources": A("Files/folders"), "dest": S("New path, or folder"), "overwrite": CONFLICT, "dry_run": B("")},
      required=["sources", "dest"], destructive=True)
def t_move(a):
    return F.move(a["sources"], a["dest"], a.get("overwrite", "error"), a.get("dry_run", False))


@tool("delete", "Delete files/folders. Default: to the Recycle Bin (undoable). permanent=true deletes for good. "
      "Drive roots, the Windows folder, Program Files and profile roots are refused.",
      {"paths": A("Files/folders"), "permanent": B("Skip the Recycle Bin (cannot be undone)"),
       "dry_run": B("List what would be deleted")}, required=["paths"], destructive=True)
def t_delete(a):
    return F.delete(a["paths"], a.get("permanent", False), a.get("dry_run", False))


@tool("batch", "Bulk operation on many files picked by a find query or a path list: move, copy, delete (Recycle Bin), "
      "or rename by pattern. DRY RUN BY DEFAULT: returns the plan; call again with dry_run=false to apply. Rename: "
      "pattern/replacement on the file name (regex by default, \\1 groups), {n} or {n:03} inserts a counter.",
      {"action": S("move|copy|delete|rename", enum=["move", "copy", "delete", "rename"]),
       "query": S("find query selecting the items"), "paths": A("Or an explicit list"), "dest": S("move/copy target folder"),
       "pattern": S("rename: what to match in the name"), "replacement": S("rename: replacement"),
       "regex": B("rename: pattern is a regex (default true)"), "case": B("rename: case-sensitive"),
       "overwrite": CONFLICT, "limit": I("Max items from the query (default 5000)"), "dry_run": B("Default true")},
      required=["action"], destructive=True)
def t_batch(a):
    dry = a.get("dry_run", True) is not False
    items = [F.P(p) for p in _list(a.get("paths"))]
    if a.get("query"):
        r = svc("search", query=a["query"], limit=_int(a.get("limit"), 5000), fields=["path"], sort="path")
        items += [x["path"].rstrip("\\") for x in r["results"]]
        if r["total"] > len(r["results"]):
            raise F.ToolError("query matches %d items, more than limit %d; narrow it or raise limit"
                              % (r["total"], len(r["results"])))
    items = list(dict.fromkeys(items))
    if a["action"] in ("move", "copy", "delete"):
        # a folder and something inside it: acting on the folder covers both
        keys = {F._norm(p) for p in items}

        def covered(p):
            d = os.path.dirname(F._norm(p))
            while d and d not in keys:
                up = os.path.dirname(d)
                if up == d:
                    return False
                d = up
            return bool(d)
        items = [p for p in items if not covered(p)]
    if not items:
        return {"count": 0, "message": "nothing selected"}
    act = a["action"]
    if act == "rename":
        if a.get("pattern") is None or a.get("replacement") is None:
            raise F.ToolError("rename needs pattern and replacement")
        plan = F.rename_plan(items, a["pattern"], a["replacement"], a.get("regex", True), a.get("case", False))
        return F.rename(plan, a.get("overwrite", "error"), dry)
    if act in ("move", "copy"):
        if not a.get("dest"):
            raise F.ToolError("dest required")
        dest = F.P(a["dest"]) + "\\"            # always INTO this folder, even for one item
        if act == "move":
            r = F.move(items, dest, a.get("overwrite", "error"), dry)
        else:
            r = F.copy(items, dest, a.get("overwrite", "error"), True, dry)
        r["count"] = len(items)
        return r
    if act == "delete":
        r = F.delete(items, False, dry)
        r["count"] = len(items)
        return r
    raise F.ToolError("action: move|copy|delete|rename")


@tool("grep", "Search file CONTENTS (regex or literal) across folders or across files picked by a find query; "
      "multi-threaded, skips binaries and .git/node_modules/build dirs. Folders are listed through the index, so "
      "huge trees start instantly.",
      {"pattern": S("Regex (default) or literal text"), "paths": A("Files or folders"), "query": S("find query picking files"),
       "include": A("Name globs, e.g. *.py"), "exclude": A("Name globs to skip"), "regex": B("Default true"),
       "case": B("Case-sensitive (default false)"), "word": B("Whole word"), "multiline": B("Pattern may span lines"),
       "context": I("Lines of context"), "output": S("lines|files|count", enum=["lines", "files", "count"]),
       "max_results": I("Default 500"), "max_file_size": I("Bytes, default 20 MB"),
       "all_dirs": B("Also search .git, node_modules, build output")}, required=["pattern"], read_only=True)
def t_grep(a):
    if not a.get("paths") and not a.get("query"):
        raise F.ToolError("give paths or query")
    files = select_files(a.get("paths"), a.get("query"), a.get("include"), a.get("exclude"), not a.get("all_dirs"))
    return F.grep(files, a["pattern"], a.get("regex", True), a.get("case", False), a.get("word", False),
                  a.get("multiline", False), a.get("context", 0), a.get("output", "lines"), a.get("max_results", 500),
                  a.get("max_file_size", 20 << 20)) | {"files_selected": len(files)}


@tool("replace_in_files", "Find and replace text across many files (keeps encodings). DRY RUN BY DEFAULT: returns "
      "counts and diffs; call again with dry_run=false to write.",
      {"pattern": S("Regex (default) or literal"), "replacement": S("Replacement (\\1 groups when regex)"),
       "paths": A("Files or folders"), "query": S("find query picking files"), "include": A("Name globs"),
       "exclude": A("Name globs"), "regex": B("Default true"), "case": B(""), "word": B(""), "dry_run": B("Default true"),
       "max_files": I("Default 2000")}, required=["pattern", "replacement"], destructive=True)
def t_replace(a):
    if not a.get("paths") and not a.get("query"):
        raise F.ToolError("give paths or query")
    files = select_files(a.get("paths"), a.get("query"), a.get("include"), a.get("exclude"))
    return F.replace_in_files(files, a["pattern"], a["replacement"], a.get("regex", True), a.get("case", False),
                              a.get("word", False), a.get("dry_run", True), a.get("max_files", 2000))


@tool("hash", "Checksums of files: md5, sha1, sha256 (default), sha512, blake2b, crc32.",
      {"paths": A("Files"), "algorithms": A("e.g. [\"sha256\",\"md5\"]")}, required=["paths"], read_only=True)
def t_hash(a):
    return F.hash_files(a["paths"], tuple(a.get("algorithms") or ["sha256"]))


@tool("compare", "Compare two files (unified diff for text, first differing byte for binary) or two folders "
      "(only-left, only-right, different files; recursive).",
      {"left": S(""), "right": S(""), "context": I("Diff context lines (default 3)"),
       "shallow": B("Folders: compare by size/time only (faster)")}, required=["left", "right"], read_only=True)
def t_compare(a):
    return F.compare(a["left"], a["right"], a.get("context", 3), a.get("shallow", False))


@tool("archive", "Create, list or extract zip / tar / tar.gz / tar.bz2 / tar.xz archives (extraction is protected "
      "against path traversal).",
      {"action": S("create|list|extract", enum=["create", "list", "extract"]), "archive": S("Archive path"),
       "sources": A("create: files/folders to add"), "dest": S("extract: target folder (default: next to the archive)"),
       "format": S("zip|tar|tar.gz|tar.bz2|tar.xz (default from extension)"), "members": A("extract: only these entries"),
       "level": I("zip compression 0-9"), "overwrite": B("")}, required=["action", "archive"])
def t_archive(a):
    return F.archive(a["action"], a["archive"], a.get("sources"), a.get("dest"), a.get("format"), a.get("members"),
                     a.get("level", 6), a.get("overwrite", False))


@tool("link", "Create or read links: hardlink, symlink, junction (folders, no admin needed), Windows .lnk shortcut; "
      "action=read shows what a link/shortcut points to.",
      {"action": S("read|hardlink|symlink|junction|shortcut", enum=["read", "hardlink", "symlink", "junction", "shortcut"]),
       "path": S("The link to create/read"), "target": S("What it points to"), "arguments": S("shortcut arguments"),
       "workdir": S("shortcut working folder"), "description": S("shortcut comment")}, required=["action", "path"])
def t_link(a):
    return F.link(a["action"], a["path"], a.get("target"), a.get("arguments"), a.get("workdir"), a.get("description"))


@tool("set_attributes", "Change attributes (read-only, hidden, system, archive, not-indexed, temporary), timestamps "
      "(ISO or 'now'), NTFS compression, or unblock downloaded files (removes Zone.Identifier).",
      {"paths": A(""), "readonly": B(""), "hidden": B(""), "system": B(""), "archive": B(""), "not_indexed": B(""),
       "temporary": B(""), "modified": S("ISO time or now"), "created": S("ISO time or now"), "accessed": S("ISO time or now"),
       "compress": B("true = NTFS-compress, false = uncompress"), "unblock": B("Remove the 'downloaded from internet' mark")},
      required=["paths"])
def t_attrs(a):
    p = a.pop("paths")
    return F.set_attributes(p, **a)


@tool("streams", "NTFS alternate data streams of a file: list, read, write, delete (e.g. Zone.Identifier).",
      {"action": S("list|read|write|delete", enum=["list", "read", "write", "delete"]), "path": S("File"),
       "name": S("Stream name"), "content": S("write: content"), "base64": B("")}, required=["action", "path"])
def t_streams(a):
    return F.streams(a["action"], a["path"], a.get("name"), a.get("content"), a.get("base64", False))


@tool("permissions", "View or change NTFS permissions (icacls): view, grant, deny, remove, reset (to inherited), "
      "set_owner. Rights: F full, M modify, RX read+execute, R read, W write, D delete.",
      {"action": S("view|grant|deny|remove|reset|set_owner", enum=["view", "grant", "deny", "remove", "reset", "set_owner"]),
       "path": S(""), "principal": S("User or group, e.g. Users or DESKTOP\\me"), "rights": S("F, M, RX, R, W, D"),
       "inherit": B("Folders: apply to children (default true)"), "recursive": B("Apply to everything under the folder")},
      required=["action", "path"])
def t_perms(a):
    return F.permissions(a["action"], a["path"], a.get("principal"), a.get("rights"), a.get("inherit", True),
                         a.get("recursive", False))


@tool("locks", "Which processes have these files open (Restart Manager) — the answer to 'file is in use'.",
      {"paths": A("Files")}, required=["paths"], read_only=True)
def t_locks(a):
    return F.locks(a["paths"])


@tool("open", "Open a file with its default app, reveal it in Explorer, open its Properties dialog, or open for editing.",
      {"path": S(""), "action": S("open|reveal|properties|edit", enum=["open", "reveal", "properties", "edit"])},
      required=["path"])
def t_open(a):
    return F.open_path(a["path"], a.get("action", "open"))


@tool("disk_info", "All drives: type, file system, label, serial, total and free space.", {}, read_only=True)
def t_disks(a):
    return F.disk_info()


@tool("convert", "Convert text files' encoding (utf-8, utf-16, cp1252, ...), line endings (lf/crlf) and BOM.",
      {"paths": A("Files"), "encoding": S("Target encoding"), "newline": S("lf|crlf", enum=["lf", "crlf"]),
       "bom": B("Add (true) or remove (false) a BOM"), "dry_run": B("")}, required=["paths"], destructive=True)
def t_convert(a):
    return F.convert(a["paths"], a.get("encoding"), a.get("newline"), a.get("bom"), a.get("dry_run", False))

