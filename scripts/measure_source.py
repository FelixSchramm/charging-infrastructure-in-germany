"""Compatibility entry point for etl/bnetza/measure_source.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.bnetza import measure_source

if __name__ == "__main__":
    sys.exit(measure_source.main())
else:
    sys.modules[__name__] = measure_source
