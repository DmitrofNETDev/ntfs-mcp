"""Index process entry point for installed packages: `python -m ntfsindex.indexer --user|--console|--service ...`.

Same as ntfs_service.py in a copy of the code. _scan_volume is imported from ntfsindex.service so worker
processes can unpickle it by that name.
"""
import sys

from .service import _scan_volume, main  # noqa: F401


def console_main():
    sys.exit(main())


if __name__ == "__main__":
    console_main()
