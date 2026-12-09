#!/usr/bin/env bash
# Scan all reachable commits and the non-ignored publication candidate.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
scanner="${GITLEAKS_BIN:-gitleaks}"
if [[ "$(git rev-list --all --count)" != 0 ]]; then
  "$scanner" git --log-opts=--all --redact --no-banner .
else
  printf '%s\n' 'Git has no reachable commits. Scanning the publication candidate.'
fi

scan_dir=$(mktemp -d)
trap 'rm -rf -- "$scan_dir"' EXIT
# Include both indexed files and new files that are eligible for publication.
git ls-files --cached --others --exclude-standard --deduplicate -z |
  tar --null -T - -cf - |
  tar -xf - -C "$scan_dir"
"$scanner" dir --redact --no-banner "$scan_dir"
