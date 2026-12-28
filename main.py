"""Sandbox entrypoint (program/v1): copy PREDICTED.json to /output.

The grading sandbox has no network and no secrets; the live bot is bot.py,
run on the entrant's own machine. This program is deterministic: same repo,
byte-identical output, every run.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        # Local runs execute from the repo root instead of /bot.
        src = Path(__file__).resolve().parent / "PREDICTED.json"
    try:
        shutil.copyfile(src, out_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"cannot copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
