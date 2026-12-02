#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$ROOT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

# Default database can be overridden with SUBTITLE_DB or by passing --db.
if [[ -z "${SUBTITLE_DB:-}" ]]; then
  export SUBTITLE_DB="$ROOT_DIR/data/subtitle_archive.db"
fi

exec python3 "$ROOT_DIR/main.py" "$@"
