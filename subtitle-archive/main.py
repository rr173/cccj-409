#!/usr/bin/env python3
"""Root launcher so the service can be started without installing the package."""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
sys.path.insert(0, str(SRC))

from subtitle_archive.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
