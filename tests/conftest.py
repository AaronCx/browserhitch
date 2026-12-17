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
def cdp_endpoint(_cdp_target: tuple[str | None, str | None]) -> str | None:
    """The throwaway target's CDP URL, or None if it isn't available (callers skip)."""
    return _cdp_target[0]


@pytest.fixture(scope="session")
def cdp_user_data_dir(_cdp_target: tuple[str | None, str | None]) -> str | None:
    """The throwaway target's user data dir, where Chrome writes DevToolsActivePort — the same
    discovery a user's real, running browser offers once remote debugging is switched on."""
    return _cdp_target[1] if _cdp_target[0] else None


@pytest.fixture(scope="session")
def _cdp_target() -> Iterator[tuple[str | None, str | None]]:
    """A throwaway headless-chromium CDP target so the attach backend is genuinely exercised.

    Yields (CDP URL, user data dir), or (None, None) if chromium is unavailable / failed to come up.
    """
    if not _CHROMIUM_EXE:
        yield None, None
        return
    user_dir = tempfile.mkdtemp(prefix="bh-cdp-")
    # Port 0: Chrome picks a free port and writes it to <user_dir>/DevToolsActivePort, the same
    # file a user's real, running Chrome writes when remote debugging is switched on.
    proc = subprocess.Popen(
        [
            _CHROMIUM_EXE,
            "--headless=new",
            "--remote-debugging-port=0",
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
    url = None
    reachable = False
    port_file = Path(user_dir) / "DevToolsActivePort"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            port = int(port_file.read_text("ascii").split()[0])
            url = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{url}/json/version", timeout=0.5):
                reachable = True
                break
        except (OSError, ValueError, IndexError):
            time.sleep(0.2)
    try:
        yield (url, user_dir) if reachable else (None, None)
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


ZEN_TEST_PORT = 8934
ZEN_TEST_TOKEN = "browserhitch-contract-token"


@pytest.fixture(scope="session")
def zen_extension() -> Iterator[dict | None]:
    """A headless Firefox-family browser (BROWSERHITCH_TEST_ZEN = its executable) running the
    browserhitch bridge extension as a temporary add-on via web-ext, preset with a test token."""
    import os
    import shutil

    exe = os.environ.get("BROWSERHITCH_TEST_ZEN")
    npx = shutil.which("npx")
    if not exe or not Path(exe).exists() or not npx:
        yield None
        return
    ext = Path(tempfile.mkdtemp(prefix="bh-ext-")) / "firefox"
    shutil.copytree(REPO_ROOT / "extension" / "firefox", ext)
    (ext / "config.js").write_text(
        f'var BH_CONFIG = {{ port: {ZEN_TEST_PORT}, token: "{ZEN_TEST_TOKEN}" }};\n', "utf-8"
    )
    proc = subprocess.Popen(
        [
            npx,
            "--yes",
            "web-ext",
            "run",
            "--source-dir",
            str(ext),
            "--firefox",
            exe,
            "--no-reload",
            "--no-input",
            "--arg=-headless",
            "--start-url",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield {"port": ZEN_TEST_PORT, "token": ZEN_TEST_TOKEN, "connect_timeout": 60}
    finally:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.terminate()


@pytest.fixture(scope="session")
def safari_remote() -> Iterator[dict | None]:
    """A Mac (BROWSERHITCH_TEST_SAFARI_SSH = user@host) for the safari_attach backend: the fixture
    pages are copied there over SSH and served on the Mac's own localhost, since its Safari can't
    reach this machine's 127.0.0.1."""
    import os
    import shutil

    host = os.environ.get("BROWSERHITCH_TEST_SAFARI_SSH")
    if not host:
        yield None
        return
    win_ssh = r"C:\Windows\System32\OpenSSH"
    ssh = os.path.join(win_ssh, "ssh.exe") if os.name == "nt" else shutil.which("ssh")
    scp = os.path.join(win_ssh, "scp.exe") if os.name == "nt" else shutil.which("scp")
    remote_dir = "/tmp/browserhitch-fixtures"
    subprocess.run([ssh, "-o", "BatchMode=yes", host, f"rm -rf {remote_dir}"], check=True)
    subprocess.run(
        [scp, "-o", "BatchMode=yes", "-r", str(FIXTURE_APP_DIR), f"{host}:{remote_dir}"],
        check=True,
    )
    port = 8999
    server = subprocess.Popen(
        [
            ssh,
            "-o",
            "BatchMode=yes",
            host,
            f"cd {remote_dir} && exec python3 -m http.server {port} --bind 127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(2)
    try:
        yield {"ssh_host": host, "base": f"http://127.0.0.1:{port}"}
    finally:
        server.terminate()
        subprocess.run(
            [ssh, "-o", "BatchMode=yes", host, f"pkill -f 'http.server {port}'"],
            capture_output=True,
        )
