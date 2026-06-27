"""Shared pytest fixtures."""

from __future__ import annotations

import functools
import http.server
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_APP_DIR = REPO_ROOT / "tests" / "fixtures" / "app"


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def example_config_path() -> Path:
    """Path to the committed browserhitch.example.toml (a valid, representative config)."""
    path = REPO_ROOT / "browserhitch.example.toml"
    assert path.is_file(), "browserhitch.example.toml must exist at the repo root"
    return path


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # noqa: D401 - silence the test server
        pass


@pytest.fixture(scope="session")
def fixture_server() -> Iterator[str]:
    """Serve tests/fixtures/app over localhost so backends hit a real URL, no live internet."""
    handler = functools.partial(_QuietHandler, directory=str(FIXTURE_APP_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def make_config(tmp_path: Path) -> Callable[[str], Path]:
    """Return a helper that writes TOML text to a temp file and returns its path."""

    def _write(text: str, name: str = "browserhitch.toml") -> Path:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    return _write
