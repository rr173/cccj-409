#!/usr/bin/env python3
"""Generate deterministic acceptance data for the subtitle archive.

Examples:
  python3 scripts/generate_acceptance_data.py --output-dir acceptance-data/small --lines 2000
  python3 scripts/generate_acceptance_data.py --output-dir acceptance-data/million --lines 1000000
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.acceptance_data import write_acceptance_bundle  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--lines", type=int, default=2000)
    args = parser.parse_args()

    if args.lines < 1:
        parser.error("--lines must be positive")

    corpus, expected = write_acceptance_bundle(args.output_dir, args.lines)
    data = json.loads(expected.read_text(encoding="utf-8"))
    print(f"wrote corpus: {corpus} ({args.lines} lines)")
    print(f"wrote expected scenario: {expected}")
    print(
        "key positions: "
        f"anchor={data['anchor_line_v1']}, rare_v1={data['rare_line_v1']}, "
        f"cited_v1={data['cited_line_v1']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
