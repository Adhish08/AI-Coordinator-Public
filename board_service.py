"""Launch a scheduled integration against an explicit board, independent of shell defaults."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("tool", choices=("board.py", "board_bot.py"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    root = args.board.expanduser().resolve()
    os.environ["TEAM_BOARD"] = str(root)
    sys.path.insert(0, str(root))
    sys.argv = [str(root / args.tool), *args.arguments]
    runpy.run_path(str(root / args.tool), run_name="__main__")


if __name__ == "__main__":
    main()
