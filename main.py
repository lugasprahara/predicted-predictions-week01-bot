"""Sandbox entrypoint for predicted-predictions-week-01.

The make.fun grading sandbox (Python 3.13, no network, no secrets)
runs this file twice and checks that /output/PREDICTED.json is
byte-identical both times.  So this program does exactly one
deterministic thing: copy PREDICTED.json from the repository root
(/bot in the sandbox) to /output/PREDICTED.json, byte for byte.

The live trading bot is bot.py; it runs on the entrant's own machine
and is never executed by the sandbox.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        # Local runs (outside the sandbox) fall back to the copy that
        # sits next to this file; in the sandbox /bot always exists.
        local = Path(__file__).resolve().parent / "PREDICTED.json"
        if local.is_file():
            src = local
    try:
        payload = src.read_bytes()
    except OSError as exc:
        print(f"PREDICTED.json could not be read from {src}: {exc}",
              file=sys.stderr)
        return 1
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "PREDICTED.json").write_bytes(payload)
    except OSError as exc:
        print(f"PREDICTED.json could not be written to {output_dir}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
