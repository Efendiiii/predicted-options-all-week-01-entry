"""Sandbox entrypoint for predicted-options-all-week-01 (Python 3.13).

The make.fun sandbox is network-isolated and holds no secrets, so this
program has a single job: copy the committed PREDICTED.json bind receipt
from the repository root (/bot) to /output/PREDICTED.json, byte for byte.
make.fun then reads the bound agent's signed option window from
predicted.gg and scores it. The live options bot (bot.py) runs outside
the sandbox on the entrant's own machine across the five NYSE sessions
(28, 29, 30, 31 Dec 2026 and 4 Jan 2027); nothing it does runs here.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

BIND_CEILING = 16384  # hard gate: PREDICTED.json must fit in 16 KiB


def main() -> int:
    repo_root = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    receipt = repo_root / "PREDICTED.json"
    if not receipt.is_file():
        print(f"PREDICTED.json not found in {repo_root}", file=sys.stderr)
        return 1
    if receipt.stat().st_size > BIND_CEILING:
        print("PREDICTED.json exceeds the 16384-byte bind ceiling",
              file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    # Copy raw bytes; re-serialising JSON could alter the signed receipt.
    shutil.copyfile(receipt, output_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
