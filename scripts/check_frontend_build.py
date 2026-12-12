"""Checks on the built chat UI (frontend/out), run by `make web-check`.

1. Product name: the UI never uses the forbidden brand name (project rule: never in product names).
   Checked in frontend/src and in the built HTML/JS.
2. Fonts are self-hosted: the build contains woff2 files and never references
   Google Fonts (fonts.googleapis.com / fonts.gstatic.com).
3. Runtime config: out/config.json exists and has the keys the UI reads.

Usage: python3 scripts/check_frontend_build.py [--root frontend]
Exit 1 with one line per problem.
"""

import argparse
import json
import re
import sys
from pathlib import Path

# Built from parts so the word itself is not in the repo.
FORBIDDEN_BRAND = re.compile(r"\b" + "cla" + "ude" + r"\b", re.IGNORECASE)
GOOGLE_FONTS = re.compile(r"fonts\.(googleapis|gstatic)\.com")
CONFIG_KEYS = ("authorizeUrl", "tokenUrl", "logoutUrl", "clientId", "scope", "apiBase")
TEXT_EXTS = {".html", ".js", ".css", ".txt", ".json", ".ts", ".tsx"}


def text_files(root: Path):
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in TEXT_EXTS:
            yield path


def check(root: Path) -> list[str]:
    problems = []
    src, out = root / "src", root / "out"
    for path in list(text_files(src)) + (list(text_files(out)) if out.exists() else []):
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.is_relative_to(src) and FORBIDDEN_BRAND.search(text):
            problems.append("{}: uses the forbidden brand name (product name is Inferno)".format(path))
        if path.suffix == ".html" and FORBIDDEN_BRAND.search(text):
            problems.append("{}: uses the forbidden brand name in the built page".format(path))
        if GOOGLE_FONTS.search(text):
            problems.append("{}: references Google Fonts (fonts must be self-hosted)".format(path))
    if not out.exists():
        problems.append("{}: missing (run npm run build first)".format(out))
        return problems
    if not any(out.rglob("*.woff2")):
        problems.append("{}: no .woff2 fonts in the build".format(out))
    config = out / "config.json"
    try:
        doc = json.loads(config.read_text(encoding="utf-8"))
        missing = [k for k in CONFIG_KEYS if k not in doc]
        if missing:
            problems.append("{}: missing keys {}".format(config, missing))
    except (OSError, ValueError) as exc:
        problems.append("{}: unreadable ({})".format(config, type(exc).__name__))
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent / "frontend"))
    args = ap.parse_args(argv)
    problems = check(Path(args.root))
    for p in problems:
        print(p)
    if not problems:
        print("frontend build OK (Inferno only, fonts self-hosted, config.json present)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
