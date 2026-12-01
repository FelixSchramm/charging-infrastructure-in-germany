"""Compatibility entry point for etl/obelis/process_obelis_ladevorgaenge.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.obelis import process_obelis_ladevorgaenge

if __name__ == "__main__":
    process_obelis_ladevorgaenge.main()
else:
    sys.modules[__name__] = process_obelis_ladevorgaenge
