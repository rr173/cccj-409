"""Command line entry point: ``python -m subtitle_archive.cli``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

from .server import serve
from .store import ArchiveStore


def default_db_path() -> str:
    return os.environ.get("SUBTITLE_DB", str(Path.cwd() / "data" / "subtitle_archive.db"))


def cmd_serve(args: argparse.Namespace) -> int:
    serve(args.db, host=args.host, port=args.port)
    return 0


def cmd_import_file(args: argparse.Namespace) -> int:
    path = Path(args.file)
    text = path.read_text(encoding="utf-8")
    store = ArchiveStore(args.db)
    play = store.import_play(
        play_id=args.play_id,
        title=args.title or path.stem,
        text=text,
    )
    version = store.get_version(play["play_id"], 1)
    print(
        json.dumps(
            {
                "play": play,
                "version": version,
                "counts": store.record_counts(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    db_default = default_db_path()
    parser = argparse.ArgumentParser(prog="subtitle-archive")
    parser.add_argument("--db", default=db_default, help="SQLite database path")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_parser = sub.add_parser("serve", help="run the HTTP service")
    serve_parser.add_argument("--db", default=argparse.SUPPRESS, help="SQLite database path")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8080)
    serve_parser.set_defaults(func=cmd_serve)

    import_parser = sub.add_parser("import-file", help="import a UTF-8 line text file as version 1")
    import_parser.add_argument("--db", default=argparse.SUPPRESS, help="SQLite database path")
    import_parser.add_argument("file", help="subtitle text file")
    import_parser.add_argument("--play-id", required=True)
    import_parser.add_argument("--title", default=None)
    import_parser.set_defaults(func=cmd_import_file)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
