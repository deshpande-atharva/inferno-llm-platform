"""Redact secrets from load-test result files, in place.

  python3 scripts/redact_report.py results/x/containment.json results/x/containment.txt

Artillery writes its --output report itself, and that report carries the target
URL. When the target is a grader URL (http://<host>/g/<token>, conformance F1)
the token would land in a results file that gets committed. This rewrites each
file with:
  - every /g/<token> path segment -> /g/<token>  (any token, no need to know it)
  - the values of GRADER_TOKEN and API_KEY from the environment, if set -> <redacted>
  - any Inferno API key (inf_ + urlsafe) -> inf_<redacted>
Missing files are skipped (a failed run may not have written one). Exit 0 always
when the files that exist were rewritten.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

GRADER_SEGMENT = re.compile(r"/g/(?!<token>)[A-Za-z0-9_\-]+")
API_KEY = re.compile(r"inf_[A-Za-z0-9_\-]{20,}")
SECRET_ENV = ("GRADER_TOKEN", "API_KEY")


def redact(text: str, env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    for name in SECRET_ENV:
        value = env.get(name, "")
        if len(value) >= 8:  # never "redact" an empty or trivial value everywhere
            text = text.replace(value, "<redacted>")
    text = GRADER_SEGMENT.sub("/g/<token>", text)
    return API_KEY.sub("inf_<redacted>", text)


def redact_file(path: Path, env: dict[str, str] | None = None) -> bool:
    """True when the file changed."""
    if not path.exists():
        return False
    before = path.read_text(errors="replace")
    after = redact(before, env)
    if after != before:
        path.write_text(after)
    return after != before


def main(argv: list[str] | None = None) -> int:
    paths = [Path(p) for p in (sys.argv[1:] if argv is None else argv)]
    if not paths:
        print(__doc__)
        return 2
    changed = [str(p) for p in paths if redact_file(p)]
    if changed:
        print("redacted secrets in: {}".format(", ".join(changed)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
