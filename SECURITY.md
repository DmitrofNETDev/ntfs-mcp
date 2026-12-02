# Security policy

## Supported versions

Only the latest release gets fixes.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private reporting instead:
the repository's Security tab, then "Report a vulnerability". Include the version (`mcp_server.py --version`),
your Windows version, whether the system service or the no-admin indexer was in use, and steps to reproduce.

You should get an answer within a week.

## What is in scope

- The system service (`NtfsMcpIndex`, LocalSystem): anything that lets a non-admin user change what it runs,
  read more than file names, sizes and dates through it, or make it act on files.
- The named pipes: impersonating the index to the MCP server, or reaching a pipe from another account or
  machine than intended.
- The installers: anything that makes them run code from a location a normal user can write to as admin.
- File tools escaping their safety guards (protected system folders, dry-run defaults, archive path checks).

## Design notes

See "Privacy and security" in the [README](README.md). ntfs-mcp makes no network connections at runtime.
The installer downloads only the release source from GitHub and, if missing, Python through winget.
