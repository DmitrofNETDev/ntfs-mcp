# Changelog

## Unreleased

- Release workflow (`release.yml`): each version tag gets a GitHub release with its notes from this changelog,
  then goes to PyPI once that is set up. It replaces `publish.yml`.

## 1.2.1 (2026-12-03)

Fixed
- Upgrading the system service from 1.0.x threw away its saved index and rescanned every drive, because 1.0.x
  snapshots carry no backend name. They are now read as MFT snapshots and catch up from the journal.

## 1.2.0 (2026-12-03): more ways to install

New
- Claude Code plugin and marketplace in this repo: `claude plugin install ntfs --marketplace DmitrofNETDev/ntfs-mcp`.
  `bin\ntfs-mcp.cmd` finds Python (`NTFS_MCP_PYTHON`, the `py` launcher, then `python`). The plugin brings a
  skill, `ntfs-files`, with the search syntax and the safe way to make bulk changes.
- Python package (`pyproject.toml`) with the commands `ntfs-mcp` and `ntfs-mcp-indexer`. It works with
  `uvx --from git+https://github.com/DmitrofNETDev/ntfs-mcp ntfs-mcp`, `uv tool install` and `pip install`.
  A PyPI publish workflow runs on each GitHub release.
- Read-only mode: `--read-only` or `NTFS_MCP_READ_ONLY=1` exposes only the 13 tools that never change files.
- README: every install route (installer, plugin, uvx, by hand), what each one sets up, and how to remove it.

Changed
- The MCP server moved to `ntfsindex/server.py`. `mcp_server.py` is now a thin launcher, so commands and
  registrations that use it keep working.
- When installed as a package, the per-user indexer starts with `python -m ntfsindex.indexer`, and
  `--install` registers `python -m ntfsindex.server`. From a throwaway uvx environment, `--install` refuses and
  explains what to do instead.
- CI builds the wheel, installs it and runs it.

## 1.1.0 (2026-12-02): first public release

New
- Works without admin rights: a per-user indexer walks every folder the account can list (file IDs included)
  and stays live through unprivileged USN journal reads (Windows 10 1709+). Started on demand by the MCP server,
  at sign-in through HKCU Run, and it exits by itself when the system service is running.
- Automatic fallback chain for index tools: system service, per-user indexer, start it, in-process engine.
- One-command installer (`irm .../install.ps1 | iex`): finds or installs Python, optional service with one UAC
  prompt, registers with Claude Code and Claude Desktop, runs a self-check. `uninstall.ps1` removes everything.
- `mcp_server.py --doctor | --install | --uninstall | --start | --stop | --version`.
- Each drive becomes searchable as soon as its own scan finishes; `find` reports drives still indexing.
- Pipe owners are verified on the client (SYSTEM service by its service PID, per-user indexer by account SID).

Fixed
- A drive whose USN journal hits a read error (disk CRC error) or a MemoryError no longer stops updating
  forever: retries with backoff, then full rescans every 30 minutes, reported in `index_status`.
- The maintenance thread (name blob, tree, snapshots) no longer dies on an error.
- A drive being rescanned was hidden from search although the old index was meant to keep answering.
- `recent_changes` could fail with "deque mutated during iteration".
- `copy` / `move` / `batch` to a folder path ending in `\` that did not exist yet created a file of that name.
- Case-only renames (`a.txt` to `A.txt`) were refused as "destination exists".
- Copying or moving a folder into itself is refused instead of recursing.
- `batch` with a folder and items inside it acted on them twice.
- Archive extraction: path check could accept a sibling folder sharing the prefix; tar links are checked too.
- `delete permanent=true` failed on Python older than 3.12 (`rmtree(onexc=)`), and removes junctions as links.
- `write_file encoding=utf-16` wrote no BOM; unknown encodings now give a clear error.
- Junctions are created through the Win32 API (paths with special characters no longer break `mklink`).
- Pipe client requests time out instead of hanging when the index does not answer.
- A squatted pipe name no longer lets another process serve fake results; the service keeps retrying.
- MCP server: malformed JSON-RPC input, non-object arguments and unknown protocol versions are handled.
- The installer no longer hardcodes a Python path or a source folder; the service refuses a user-writable Python.

## 1.0.1 (2026-11-29)
- install.ps1 also copies mcp_server.py to C:\Program Files\ntfs-mcp.

## 1.0.0 (2026-11-28)
- First version: MFT reader, USN journal tail, in-RAM index, LocalSystem service via ctypes SCM, named-pipe
  protocol, stdio MCP server with 29 tools, installer, smoke test.
