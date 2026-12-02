#!/usr/bin/env bash
# Run unit tests and the end-to-end acceptance suite.
#   scripts/verify.sh            # fast 2,000-line acceptance
#   scripts/verify.sh --million # full 1,000,000-line performance sample
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$ROOT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

python3 -m unittest discover -s "$ROOT_DIR/tests" -v

if [[ "${1:-}" == "--million" ]]; then
  python3 "$ROOT_DIR/scripts/acceptance_check.py" \
    --million \
    --work-dir "$ROOT_DIR/acceptance-run/million"
else
  python3 "$ROOT_DIR/scripts/acceptance_check.py" \
    --lines 2000 \
    --work-dir "$ROOT_DIR/acceptance-run/small"
fi
