"""ntfs MCP server, run from a copy of the code: `python -I -B mcp_server.py [--doctor|--install|...]`.

The server itself is ntfsindex/server.py (also installed as the `ntfs-mcp` command by pip / uv).
"""
import os
import sys

if sys.version_info < (3, 9):
    sys.stderr.write("ntfs-mcp needs Python 3.9 or newer (this is %s)\n" % sys.version.split()[0])
    sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ntfsindex.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
