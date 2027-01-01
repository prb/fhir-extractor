from __future__ import annotations

from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Create the gitignored parent used by the configured pytest basetemp."""

    (Path(config.rootpath) / "scratch").mkdir(exist_ok=True)
