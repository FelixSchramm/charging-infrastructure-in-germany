"""Compatibility entry point for etl/kba/update_kba_data.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.kba import update_kba_data

if __name__ == "__main__":
    update_kba_data.main()
else:
    sys.modules[__name__] = update_kba_data
