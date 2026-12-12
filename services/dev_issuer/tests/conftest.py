"""Dev issuer tests: put services/dev_issuer (issuer.py) and the gateway
(app.jwt_auth, for the same-code-path test) on sys.path (--import-mode=importlib)."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for path in (HERE.parent, HERE.parent.parent / "gateway"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
