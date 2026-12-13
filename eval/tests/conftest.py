"""pytest runs with --import-mode=importlib; put eval/ on sys.path so the tests
can import inferno_eval (eval/ is not an installed package)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
