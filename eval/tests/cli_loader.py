"""Import eval/cli.py as a module for tests (it is a script, not part of the package)."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("eval_cli", Path(__file__).resolve().parent.parent / "cli.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)
