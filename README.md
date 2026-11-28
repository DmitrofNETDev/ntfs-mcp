# ntfs-mcp

Instant file search and every file operation for Claude on Windows, over an in-memory NTFS index.
Pure Python 3 standard library (ctypes for Win32). No packages, no downloads.

```
Claude Code ──stdio──> mcp_server.py (runs as the user: all file operations)
                           │  JSON lines over \\.\pipe\ntfs-mcp  (ACL: SYSTEM, Administrators, one user)
                           v
                 NtfsMcpIndex service (LocalSystem, C:\Program Files\ntfs-mcp)
                   ├─ boot: raw read of each volume's $MFT  -> names, parents, sizes, times, attributes
                   │        (fallback: FSCTL_ENUM_USN_DATA; restart: snapshot + journal catch-up)
                   ├─ live: FSCTL_READ_USN_JOURNAL every second -> apply creates/deletes/renames, refresh size/times
                   ├─ RAM:  column arrays indexed by MFT record number + one lower-cased name blob (str.find/re at C speed)
                   │        + children map for subtree / folder sizes
                   └─ snapshots every 15 min in C:\ProgramData\ntfs-mcp\<drive>.snapshot
```

Why the split: the service needs admin rights to read the raw volume, but it only answers read-only index
queries. Every change to files happens in the MCP server with the user's own rights, so the pipe never
becomes a way to act as SYSTEM. The service code is copied to Program Files (admin-only) for the same reason.

## Install

```powershell
# elevated
D:\Dev\ntfs-mcp\install.ps1          # copies code, locks ACLs, creates + starts the service
D:\Dev\ntfs-mcp\uninstall.ps1        # removes it (-KeepData keeps config/snapshots)
```

Claude Code registration (user scope, in `~/.claude.json`):

```json
"mcpServers": { "ntfs": { "type": "stdio", "command": "C:\\Program Files\\Python315\\python.exe",
                          "args": ["-I", "-B", "D:\\Dev\\ntfs-mcp\\mcp_server.py"] } }
```

Config: `C:\ProgramData\ntfs-mcp\config.json` (`volumes` "auto" or ["C","D"], `exclude`, `poll_seconds`,
`snapshot_minutes`, `create_journal`, `journal_max_mb`, `allow_sid`). Log: `C:\ProgramData\ntfs-mcp\service.log`.

## Tools (29)

Index: `find`, `index_status`, `recent_changes`, `folder_sizes`, `duplicates`, `reindex`.
Files: `stat`, `list_dir`, `read_file`, `write_file`, `edit_file`, `make_dir`, `copy`, `move`, `delete`
(Recycle Bin by default), `batch` (query-driven move/copy/delete/rename, dry run by default), `grep`,
`replace_in_files` (dry run by default), `hash`, `compare`, `archive` (zip/tar), `link`
(hardlink/symlink/junction/.lnk), `set_attributes` (attributes, times, NTFS compression, unblock), `streams`
(ADS), `permissions` (icacls), `locks` (Restart Manager), `open`, `disk_info`, `convert`.

Guards: drive roots, the Windows folder, Program Files, ProgramData, profile roots and `.claude` cannot be
deleted, moved or overwritten.

## Query language (find)

Everything-style. Space = AND, `|` = OR, `!` = NOT, `( )`, `"quotes"`.
`*.py`, `ext:py;ts`, `size:>10mb`, `size:1mb..1gb`, `size:huge`, `dm:today`, `dm:last2hours`, `dm:>2026-11-01`,
`dc:2026-11`, `infolder:"C:\x"`, `parent:"C:\x"`, `D:\AI\` (under a folder), `\src\` (path contains),
`drive:D`, `file:`, `folder:node_modules`, `attrib:H`, `len:>200`, `empty:`, `regex:^IMG_\d+\.jpg$`,
`case:`, `ww:`, `wfn:`, `startwith:`, `endwith:`, `path:`.

## Dev mode (no admin)

```powershell
python -I -B ntfs_service.py --console --backend scan --root D:\ --pipe ntfs-mcp-dev --data-dir $env:TEMP\ntfs-mcp-dev
python -I -B tests\smoke_mcp.py ntfs-mcp-dev D:\Dev\ntfs-mcp
```

## Limits

- NTFS only (fixed drives). Other drives: run a `scan` root, or use the file tools directly.
- Hard links are indexed under their first name only.
- Updates land within about a second (journal poll); content tools walk folders under 20,000 files instead of
  trusting the index, so fresh files are never missed.
- RAM: roughly 150-250 bytes per indexed entry.
