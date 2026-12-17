#!/usr/bin/env bash
# Graded repo zip: git archive of main + a scrubbed design/ folder, scanned for secrets.
#   scripts/make_submission_zip.sh [--ref main] [--out dist/inferno-llm-platform.zip] [--check-secrets FILE...]
# Exit 1 (and no zip) if the scan finds a token, account id, hostname, password or the
# coding assistant's name. Details: scripts/submission_zip.py.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$here/submission_zip.py" "$@"
