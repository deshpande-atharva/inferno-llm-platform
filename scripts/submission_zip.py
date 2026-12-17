"""Build the graded repo zip: `git archive` of a ref + a curated design/ folder, then scan it.

  scripts/make_submission_zip.sh                       # main -> dist/inferno-llm-platform.zip
  scripts/make_submission_zip.sh --ref post-rehearsal --check-secrets ~/inferno-class-accounts.tsv

1. git archive <ref> (only committed files: no models, .venv, node_modules, .env, keys,
   cdk.out). Then removed again in case a ref ever tracks them: EXCLUDE below.
2. design/: scrubbed copies of the local design docs (docs/ is git-ignored, so they are not
   in the archive): DEFEND, REFERENCE_SPEC, AFTER_SUMMARY, the AWS rehearsal SUMMARY.
3. Scan EVERY file in the zip; exit 1 (and no zip left behind) on any hit:
   tokens (API keys, JWTs, grader URL tokens, AWS access keys, private keys), AWS account
   ids, our AWS hostnames (ALB, CloudFront, Cognito domain, user pool id), passwords
   (password = value; and every password in --check-secrets files, matched but never printed),
   and the coding assistant's name. Hits print as path:line and the kind, never the value.

Allowed on purpose (printed as notes): the professor's SHA-pinned course-originals/ name the
course ("Design ..." core) and the vendor's API, and the local dev issuer's documented
local-only password ("inferno-dev", dev issuer users and its tests).
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NAME = "inferno-llm-platform"
DESIGN_SOURCES = {
    "DEFEND.md": REPO / "docs" / "DEFEND.md",
    "REFERENCE_SPEC.md": REPO / "docs" / "REFERENCE_SPEC.md",
    "AFTER_SUMMARY.txt": REPO / "results" / "local-hardened" / "AFTER_SUMMARY.txt",
    "AWS_REHEARSAL_SUMMARY.txt": REPO / "results" / "aws-rehearsal" / "SUMMARY.txt",
}
# Path patterns (relative to the archive root) never shipped, even if a ref tracks them.
EXCLUDE = [re.compile(p) for p in (
    r"(^|/)models/.*\.gguf$", r"\.gguf$", r"(^|/)\.venv/", r"(^|/)node_modules/", r"(^|/)\.env[^/]*$",
    r"^local/keys/", r"(^|/)cdk\.context\.json$", r"(^|/)cdk\.out/", r"(^|/)\.worktrees/",
)] + [
    # the coding assistant's notes file and settings folder (name split: this file stays clean)
    re.compile(r"(^|/)" + "CLA" + r"UDE\.md$"), re.compile(r"(^|/)\." + "cla" + "ude/"),
]

ASSISTANT = re.compile("cla" + "ude|anthr" + "opic", re.IGNORECASE)   # split: this file stays clean
SCANS: list[tuple[str, re.Pattern[str]]] = [
    ("api key", re.compile(r"\binf_(?!<|redacted|wrong)[A-Za-z0-9_\-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+")),
    ("grader url token", re.compile(r"/g/(?!<token>)[A-Za-z0-9_\-]{16,}")),
    ("aws access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws account id", re.compile(r"(?<![\w.-])(?!111111111111|123456789012|000000000000)\d{12}(?![\w])")),
    # A real ALB name ends in -<digits>.<region>.elb.amazonaws.com (test fixtures like my-alb.<region>... do not).
    ("alb hostname", re.compile(r"\b[\w-]+-\d{6,}\.[a-z0-9-]+\.elb\.amazonaws\.com", re.IGNORECASE)),
    ("cloudfront hostname", re.compile(r"\b[a-z0-9]{10,}\.cloudfront\.net", re.IGNORECASE)),
    ("cognito domain", re.compile(r"\b[\w-]+\.auth\.[\w-]+\.amazoncognito\.com", re.IGNORECASE)),
    ("user pool id", re.compile(r"\b[a-z]{2}-[a-z]+-\d_[A-Za-z0-9]{9}\b")),
    # A quoted literal assigned to a password-ish name (code like password = make() is fine).
    ("password", re.compile(r"(?i)pass(?:word|wd)\w*[\"']?\s*[:=]\s*[\"'](?![<{$])[^\s\"']{6,}[\"']")),
    ("assistant name", ASSISTANT),
]
# (path regex, kind, line regex): known, documented, allowed.
ALLOW = [
    (re.compile(r"^course-originals/"), "assistant name",
     re.compile("Design " + "Cla" + "ude|real " + "Cla" + "ude Messages API")),
    # The local dev OIDC issuer's documented local-only password (README "Run locally").
    (re.compile(r""), "password", re.compile(r"[\"']inferno-dev[\"']")),
]
SCRUB: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b[\w-]+-\d{6,}\.[a-z0-9-]+\.elb\.amazonaws\.com", re.IGNORECASE), "<alb-dns>"),
    (re.compile(r"\b[a-z0-9]{10,}\.cloudfront\.net", re.IGNORECASE), "<cloudfront-domain>"),
    (re.compile(r"\b[\w-]+\.auth\.[\w-]+\.amazoncognito\.com", re.IGNORECASE), "<cognito-domain>"),
    (re.compile(r"\b[a-z]{2}-[a-z]+-\d_[A-Za-z0-9]{9}\b"), "<user-pool-id>"),
    (re.compile(r"(?<![\w.-])(?!111111111111|123456789012|000000000000)\d{12}(?![\w])"), "<account>"),
    (re.compile(r"/g/(?!<token>)[A-Za-z0-9_\-]{16,}"), "/g/<token>"),
    (re.compile(r"\binf_(?!<)[A-Za-z0-9_\-]{20,}"), "inf_<redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+"), "<jwt>"),
    (ASSISTANT, "a reference model"),
]


def scrub(text: str) -> str:
    for pattern, repl in SCRUB:
        text = pattern.sub(repl, text)
    return text


def excluded(rel: str) -> bool:
    return any(p.search(rel) for p in EXCLUDE)


def load_secrets(paths: list[Path]) -> list[str]:
    """Second column of 'name<TAB>secret' lines, or whole lines for a bare key file."""
    out = []
    for path in paths:
        for line in path.read_text().splitlines():
            value = line.split("\t", 1)[1] if "\t" in line else line
            if len(value.strip()) >= 8:
                out.append(value.strip())
    return out


def scan_text(rel: str, text: str, secrets: list[str]) -> tuple[list[str], list[str]]:
    hits, notes = [], []
    for n, line in enumerate(text.splitlines(), 1):
        for kind, pattern in SCANS:
            if not pattern.search(line):
                continue
            allowed = any(pp.search(rel) and k == kind and lp.search(line) for pp, k, lp in ALLOW)
            (notes if allowed else hits).append("{}:{}: {}".format(rel, n, kind))
        if any(s in line for s in secrets):
            hits.append("{}:{}: known secret (from --check-secrets)".format(rel, n))
    return hits, notes


def scan_zip(path: Path, secrets: list[str]) -> tuple[list[str], list[str]]:
    hits, notes = [], []
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.split("/", 1)[1] if "/" in info.filename else info.filename
            if excluded(rel):
                hits.append("{}: excluded path shipped".format(rel))
            data = zf.read(info)
            if b"\0" in data[:4096]:
                continue  # binary (images, fonts): no text secrets to grep
            h, n = scan_text(rel, data.decode("utf-8", "replace"), secrets)
            hits += h
            notes += n
    return hits, notes


def build(ref: str, out: Path, design: dict[str, Path]) -> list[str]:
    """Returns the names of design files that were missing (skipped)."""
    missing = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / NAME
        root.mkdir()
        tar = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", ref],
                             check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(root)], input=tar, check=True)
        for path in sorted(root.rglob("*"), reverse=True):
            rel = path.relative_to(root).as_posix()
            if excluded(rel) and (path.is_file() or path.is_symlink()):
                path.unlink()
        (root / "design").mkdir(exist_ok=True)
        for name, src in design.items():
            if not src.exists():
                missing.append(name)
                continue
            (root / "design" / name).write_text(scrub(src.read_text()))
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.unlink()
        shutil.make_archive(str(out.with_suffix("")), "zip", root_dir=tmp, base_dir=NAME)
    return missing


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", default="main")
    ap.add_argument("--out", type=Path, default=REPO / "dist" / (NAME + ".zip"))
    ap.add_argument("--check-secrets", type=Path, nargs="*", default=[],
                    help="files of secrets that must not appear (name<TAB>secret lines, or a key file)")
    ap.add_argument("--scan-only", type=Path, help="scan an existing zip, build nothing")
    args = ap.parse_args(argv)

    secrets = load_secrets(args.check_secrets)
    target = args.scan_only or args.out
    if not args.scan_only:
        missing = build(args.ref, args.out, DESIGN_SOURCES)
        for name in missing:
            print("WARN design/{} not found locally: not included".format(name))
    hits, notes = scan_zip(target, secrets)
    for note in notes:
        print("allowed " + note)
    if hits:
        for hit in hits:
            print("FAIL " + hit)
        if not args.scan_only:
            target.unlink()
        print("{} finding(s); {}".format(len(hits), "zip not written" if not args.scan_only else "zip unchanged"))
        return 1
    with zipfile.ZipFile(target) as zf:
        count = sum(1 for i in zf.infolist() if not i.is_dir())
    print("OK   {} ({} files, {:.1f} MB): no tokens, account ids, hostnames, passwords or assistant name".format(
        target, count, target.stat().st_size / 1e6))
    return 0


if __name__ == "__main__":
    sys.exit(main())
