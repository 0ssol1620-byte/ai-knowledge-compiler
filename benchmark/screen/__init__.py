"""Screening tools.

``akc_absorption`` (shadow-only statistics: McNemar, bootstrap) is deliberately outside the wheel
(``pyproject.toml``), so only pytest's ``pythonpath`` setting finds it. ``unittest discover`` (the
CI step "Run benchmark metric tests") has no such setting, so importing any module of this package
makes the source tree's copy importable, appended LAST so an installed one still wins.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ABSORPTION_SRC = Path(__file__).resolve().parents[2] / "packages" / "absorption" / "src"
if _ABSORPTION_SRC.is_dir() and str(_ABSORPTION_SRC) not in sys.path:
    sys.path.append(str(_ABSORPTION_SRC))
