"""Shared pytest fixtures."""

from __future__ import annotations

import functools
import http.server
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_APP_DIR = REPO_ROOT / "tests" / "fixtures" / "app"


def _chromium_executable() -> str | None:
    """Resolve the Playwright chromium binary path at collection time (outside any event loop)."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = p.chromium.executable_path
            return exe if exe and Path(exe).exists() else None
    except Exception:
        return None


_CHROMIUM_EXE = _chromium_executable()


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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def cdp_endpoint() -> Iterator[str | None]:
    """A throwaway headless-chromium CDP target so the attach backend is genuinely exercised.

    Yields the CDP URL, or None if chromium is unavailable / failed to come up (callers skip).
    """
    if not _CHROMIUM_EXE:
        yield None
        return
    port = _free_port()
    user_dir = tempfile.mkdtemp(prefix="bh-cdp-")
    proc = subprocess.Popen(
        [
            _CHROMIUM_EXE,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    reachable = False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            with urllib.request.urlopen(f"{url}/json/version", timeout=0.5):
                reachable = True
                break
        except OSError:
            time.sleep(0.2)
    try:
        yield url if reachable else None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(user_dir, ignore_errors=True)


@pytest.fixture
def make_config(tmp_path: Path) -> Callable[[str], Path]:
    """Return a helper that writes TOML text to a temp file and returns its path."""

    def _write(text: str, name: str = "browserhitch.toml") -> Path:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    return _write
