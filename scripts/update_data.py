"""Compatibility entry point for etl/bnetza/update_data.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.bnetza import update_data

if __name__ == "__main__":
    update_data.main()
else:
    sys.modules[__name__] = update_data
