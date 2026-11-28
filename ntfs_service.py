"""Entry point for the index service. Run with `python -I -B ntfs_service.py --service|--console ...`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ntfsindex.service import _scan_volume, main  # noqa: E402,F401  (_scan_volume: picklable for the process pool)

if __name__ == "__main__":
    main()
