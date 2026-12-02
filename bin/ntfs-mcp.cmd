@echo off
rem Starts the ntfs MCP server with the Python 3.9+ found on this PC (used by the Claude Code plugin).
rem Set NTFS_MCP_PYTHON to a python.exe to choose one. Only the server writes to stdout.
setlocal
set "ROOT=%~dp0.."
if defined NTFS_MCP_PYTHON (
  "%NTFS_MCP_PYTHON%" -I -B "%ROOT%\mcp_server.py" %*
  exit /b
)
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -I -B "%ROOT%\mcp_server.py" %*
  exit /b
)
where python >nul 2>nul
if not errorlevel 1 (
  python -I -B "%ROOT%\mcp_server.py" %*
  exit /b
)
echo ntfs-mcp: Python 3.9 or newer was not found. Install it with: winget install Python.Python.3.13 1>&2
exit /b 1
