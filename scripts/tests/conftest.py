"""pytest runs with --import-mode=importlib, which does not put this folder on
sys.path; add it so the tests can share the _load helper."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
