#!/usr/bin/env bash
# Phase 9 deploys go only through this wrapper: a profile always passes its flags.
#   scripts/aws_up.sh list
#   scripts/aws_up.sh deploy --profile production|grading|scenario-X [--set k=v] [--apply]
#   scripts/aws_up.sh verify --profile production|grading|scenario-X
#   scripts/aws_up.sh unstick [--apply]   (cdk destroy stuck on an ECS service; aws_teardown.py)
# Details: scripts/aws_profiles.py. deploy without --apply only prints the command.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$here/aws_profiles.py" "$@"
