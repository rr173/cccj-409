#!/usr/bin/env bash
# Run unit tests and the end-to-end acceptance suite.
#   scripts/verify.sh            # fast 2,000-line acceptance + projection E2E
#   scripts/verify.sh --million # full 1,000,000-line performance sample
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$ROOT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

python3 -m unittest discover -s "$ROOT_DIR/tests" -v

python3 "$ROOT_DIR/scripts/projection_check.py" \
  --work-dir "$ROOT_DIR/acceptance-run/projection"

python3 "$ROOT_DIR/scripts/tour_check.py" \
  --work-dir "$ROOT_DIR/acceptance-run/tour"

python3 "$ROOT_DIR/scripts/finance_check.py" \
  --work-dir "$ROOT_DIR/acceptance-run/finance"

if [[ "${1:-}" == "--million" ]]; then
  python3 "$ROOT_DIR/scripts/acceptance_check.py" \
    --million \
    --work-dir "$ROOT_DIR/acceptance-run/million"
else
  python3 "$ROOT_DIR/scripts/acceptance_check.py" \
    --lines 2000 \
    --work-dir "$ROOT_DIR/acceptance-run/small"
fi
