#!/usr/bin/env python3
"""ASCII-only check for the repo (course convention: no smart quotes, em dashes, emoji).

Scans every git-tracked file plus untracked files that are not git-ignored (so a
new file is caught before it is committed). Binary files are skipped by
extension, by excluded directory, and by content (a NUL byte means binary).

  python3 scripts/check_ascii.py                 # whole repo
  python3 scripts/check_ascii.py docs/PLAN.md    # specific files (even ignored ones)
  python3 scripts/check_ascii.py --tracked-only  # exactly what CI sees

Exit 0 when clean, 1 when any non-ASCII byte is found (one line per hit:
path:line:col: U+XXXX 'char'), 2 on usage or git errors.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Directory names skipped anywhere in a path.
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "cdk.out",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
}

# Binary or generated formats, skipped by extension (lowercase).
SKIP_EXTS = {
    ".gguf", ".bin", ".safetensors", ".onnx", ".pt", ".pth", ".npy", ".npz", ".pkl",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg", ".pdf",
    ".zip", ".gz", ".tgz", ".tar", ".xz", ".7z",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".wav", ".mov",
    ".pyc", ".so", ".dll", ".exe", ".class", ".jar",
}

SNIFF_BYTES = 8192


def git_files(tracked_only: bool) -> list[str]:
    cmd = ["git", "ls-files", "-z", "--cached"]
    if not tracked_only:
        cmd += ["--others", "--exclude-standard"]
    try:
        out = subprocess.run(cmd, cwd=REPO_ROOT, check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        print("check_ascii: cannot list files with git: {}".format(exc), file=sys.stderr)
        sys.exit(2)
    return sorted({p for p in out.decode("utf-8", "surrogateescape").split("\0") if p})


def skipped(rel: str) -> bool:
    path = Path(rel)
    if any(part in SKIP_DIRS for part in path.parts[:-1]):
        return True
    return path.suffix.lower() in SKIP_EXTS


def describe(raw: bytes) -> str:
    """Human-readable name for the offending character(s)."""
    try:
        ch = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "byte 0x{:02X} (not valid UTF-8)".format(raw[0])
    name = unicodedata.name(ch, "UNKNOWN")
    return "U+{:04X} {} {!r}".format(ord(ch), name, ch)


def scan(path: Path, rel: str) -> list[str]:
    try:
        data = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError):
        return []  # deleted in the working tree, or a submodule
    if b"\0" in data[:SNIFF_BYTES]:
        return []  # binary
    problems = []
    for lineno, line in enumerate(data.split(b"\n"), start=1):
        if line.isascii():
            continue
        text = line.decode("utf-8", "surrogateescape")
        col = 0
        for ch in text:
            col += 1
            if ord(ch) < 128:
                continue
            if 0xDC80 <= ord(ch) <= 0xDCFF:  # undecodable byte
                raw = bytes([ord(ch) - 0xDC00])
            else:
                raw = ch.encode("utf-8")
            problems.append("{}:{}:{}: {}".format(rel, lineno, col, describe(raw)))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", help="files to check (default: all git files)")
    parser.add_argument("--tracked-only", action="store_true", help="ignore untracked files")
    args = parser.parse_args(argv)

    if args.paths:
        targets = []
        for p in args.paths:
            path = Path(p).resolve()
            try:
                rel = str(path.relative_to(REPO_ROOT))
            except ValueError:
                rel = p
            targets.append((path, rel))
    else:
        targets = [(REPO_ROOT / rel, rel) for rel in git_files(args.tracked_only) if not skipped(rel)]

    problems = []
    for path, rel in targets:
        problems.extend(scan(path, rel))

    if problems:
        for line in problems:
            print(line)
        files = len({p.split(":", 1)[0] for p in problems})
        print("check_ascii: FAIL, {} non-ASCII character(s) in {} file(s)".format(len(problems), files))
        return 1
    print("check_ascii: OK, {} file(s) checked".format(len(targets)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
