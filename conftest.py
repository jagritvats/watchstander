"""Test-wide settings, loaded by pytest before any test module imports Typer.

Under GitHub Actions (or FORCE_COLOR / PY_COLORS) Typer forces a colour terminal, so CLI error
text arrives split by escape codes and tests that look for an option name fail only in CI.
"""

import os

os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
os.environ.setdefault("COLUMNS", "200")
