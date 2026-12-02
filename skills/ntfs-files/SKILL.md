---
name: ntfs-files
description: How to use the ntfs MCP tools well on Windows. Use when finding files anywhere on the PC, sizing folders or cleaning up disk space, checking what changed on disk, or moving, renaming or deleting many files.
---

# Using the ntfs tools

## Finding files

Use `find` before Glob, `dir /s` or `Get-ChildItem -Recurse`: it searches every drive in milliseconds.

Query syntax (close to voidtools Everything):

- space = AND, `|` = OR, `!` = NOT, `( )` groups, `"quotes"` for names with spaces
- `*.py`, `report?.docx`: wildcards match the whole name; plain words match anywhere in the name
- `ext:py;ts`, `size:>10mb`, `size:1mb..1gb`
- `dm:today`, `dm:last2hours`, `dm:>2026-11-01`, `dc:2026-11` (dm = modified, dc = created)
- `infolder:"C:\Users\me\Documents"` (recursive), `parent:"C:\x"` (direct children only)
- `drive:D`, `file:`, `folder:node_modules`, `attrib:H`, `regex:^IMG_\d+\.jpe?g$`

Sort with `sort` (name, path, size, modified, created) and `descending: true`. Use `limit: 0` to only count.

If `find` reports drives still indexing, or results look stale, call `index_status`.

## Disk space

`folder_sizes` gives recursive sizes from the index without walking the disk. Start at a drive root with
`depth: 1`, then drill into the biggest folder. `duplicates` with `by: content` finds wasted space.

## What changed

`recent_changes` lists creates, deletes, renames and modifications from the change journal, for example after an
installer ran. Filter with `contains`, `actions` or `drive`.

## Changing files safely

- `batch` (move, copy, delete, rename many files) and `replace_in_files` are dry runs until `dry_run: false`.
  Show the user the dry-run result and get a yes before running it for real.
- `delete` sends to the Recycle Bin. Use `permanent: true` only when the user asks for it.
- System folders, drive roots and user profile roots are protected and cannot be deleted or moved.
- If a file is "in use", `locks` shows which process holds it.
