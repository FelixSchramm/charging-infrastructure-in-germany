"""Compatibility entry point for etl/bnetza/update_data_official.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.bnetza import update_data_official

if __name__ == "__main__":
    update_data_official.cli()
else:
    sys.modules[__name__] = update_data_official
