"""Launcher for the RTR-10 canary: puts the repo on sys.path, then runs same_condition.canary.

py -3.13 run_canary.py plan --config CONFIG.json          # dry run, no network, no spend
py -3.13 run_canary.py run --config CONFIG.json --execute # spends (hard cap USD 20)
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE)]  # repo root (benchmark.*), same_condition

from same_condition.canary import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
