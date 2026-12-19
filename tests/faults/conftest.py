import sys
from pathlib import Path

# Fault suites reuse the integration harnesses (tests/integration/*.py).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
