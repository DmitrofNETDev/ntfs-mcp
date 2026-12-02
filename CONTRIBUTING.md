# Contributing

Bug reports, fixes and ideas are welcome.

## Reporting a bug

Open an issue with:

- the output of `python mcp_server.py --doctor`;
- what you asked Claude or which tool you called, and what happened;
- the relevant lines of `%LOCALAPPDATA%\ntfs-mcp\service.log` or `C:\ProgramData\ntfs-mcp\service.log`.

Logs and snapshots contain file paths. Remove anything private before posting.

## Making a change

1. Fork, then create a branch.
2. Keep to the Python standard library (Python 3.9+, Windows only). No third-party dependencies.
3. Run the checks below. None of them need admin rights.
4. Add a line to `CHANGELOG.md` under an "Unreleased" heading.
5. Open a pull request saying what changed and how you tested it.

```powershell
python -I -B -m unittest discover -s tests
python -I -B ntfs_service.py --console --backend user --volumes D --pipe ntfs-mcp-dev --data-dir $env:TEMP\ntfs-dev
# in a second window:
$env:NTFS_MCP_PIPE = 'ntfs-mcp-dev'
python -I -B tests\smoke_mcp.py ntfs-mcp-dev $PWD
python -I -B tests\live_test.py D:\some\scratch\folder
```

Changes to the system service (`--backend mft`, `--service`) need an elevated test: run `install-service.ps1`
as administrator and check `index_status`.

## Layout

- `ntfsindex/server.py`: stdio MCP server and the `--install`/`--doctor` command line (`ntfs-mcp` command);
  `mcp_server.py` runs it from a copy of the code.
- `ntfsindex/indexer.py` and `ntfs_service.py`: entry points of the indexer (service, per-user or console).
- `.claude-plugin/`, `bin/ntfs-mcp.cmd`, `skills/`: the Claude Code plugin and its marketplace entry. Check them
  with `claude plugin validate .`. Keep the version in `plugin.json`, `marketplace.json` and
  `ntfsindex/__init__.py` the same.
- `pyproject.toml`: the Python package (no dependencies).
- `ntfsindex/`: `mft.py` and `usn.py` (NTFS reading), `index.py` (in-RAM index), `query.py` (search syntax),
  `service.py` (indexer engine), `pipe.py` and `client.py` (named pipe and fallback chain), `tools.py` and
  `fileops.py` (MCP tools), `setup.py` (registration), `winapi.py` (ctypes).

## Code of conduct

Be kind and assume good faith. Harassment is not tolerated.
