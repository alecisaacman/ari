"""`python -m ari_core.modules.conductor ...` runs `ari coord ...` without the rest of ari."""

from __future__ import annotations

import argparse
import sys

from ...core.paths import DB_PATH
from .cli import add_parsers, handle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ari_core.modules.conductor")
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_parsers(subparsers)
    args = parser.parse_args(["coord", *(sys.argv[1:] if argv is None else argv)])
    return handle(args, db_path=DB_PATH)


if __name__ == "__main__":
    raise SystemExit(main())
