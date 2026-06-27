"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def example_config_path() -> Path:
    """Path to the committed browserhitch.example.toml (a valid, representative config)."""
    path = REPO_ROOT / "browserhitch.example.toml"
    assert path.is_file(), "browserhitch.example.toml must exist at the repo root"
    return path


@pytest.fixture
def make_config(tmp_path: Path) -> Callable[[str], Path]:
    """Return a helper that writes TOML text to a temp file and returns its path."""

    def _write(text: str, name: str = "browserhitch.toml") -> Path:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    return _write
