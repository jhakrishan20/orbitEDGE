"""Make `orbitedge` importable from the source tree without an install.

Handy for `pytest` on a fresh checkout; `make build` still installs the package properly.
"""
import sys
from pathlib import Path

PY_SRC = Path(__file__).resolve().parent / "py"
if str(PY_SRC) not in sys.path:
    sys.path.insert(0, str(PY_SRC))
