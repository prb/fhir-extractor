from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def _primary_checkout(root: Path) -> Path:
    """Find the primary checkout so worktrees share its gitignored scratch/."""

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return root
    if result.returncode != 0:
        return root
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (root / common_dir).resolve()
    if common_dir.name == ".git":
        return common_dir.parent
    return root


def pytest_configure(config: pytest.Config) -> None:
    """Place pytest temporary directories in the primary checkout's scratch/."""

    if config.option.basetemp is not None:
        return
    root = Path(config.rootpath)
    primary = _primary_checkout(root)
    label = "pytest" if root.resolve() == primary.resolve() else f"pytest-{root.name}"
    scratch = primary / "scratch"
    scratch.mkdir(exist_ok=True)
    config.option.basetemp = str(scratch / label)
