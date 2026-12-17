"""Find the DevTools endpoint of a Chromium-family browser the user is already running.

Since Chrome 136, ``--remote-debugging-port`` is ignored for the default (real) profile. Since
Chrome 144 the sanctioned way to automate the user's real, running browser is:

1. the user enables remote debugging at ``chrome://inspect/#remote-debugging`` (Edge:
   ``edge://inspect/#remote-debugging``), which makes the browser write a ``DevToolsActivePort``
   file (port on line 1, WebSocket path on line 2) into its user data directory;
2. a client connects to ``ws://127.0.0.1:<port><path>`` and the browser asks the user to allow it.

This is the same discovery Chrome DevTools MCP (``--autoConnect``) and Puppeteer use. Reading the
file never connects, so it never triggers the permission prompt.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

PORT_FILE = "DevToolsActivePort"


@dataclass(frozen=True)
class KnownBrowser:
    title: str
    inspect_url: str
    windows: str  # relative to %LOCALAPPDATA%
    mac: str  # relative to ~/Library/Application Support
    linux: str  # relative to ~/.config


KNOWN_BROWSERS: dict[str, KnownBrowser] = {
    "chrome": KnownBrowser(
        "Chrome",
        "chrome://inspect/#remote-debugging",
        "Google/Chrome/User Data",
        "Google/Chrome",
        "google-chrome",
    ),
    "edge": KnownBrowser(
        "Edge",
        "edge://inspect/#remote-debugging",
        "Microsoft/Edge/User Data",
        "Microsoft Edge",
        "microsoft-edge",
    ),
    "brave": KnownBrowser(
        "Brave",
        "brave://inspect/#remote-debugging",
        "BraveSoftware/Brave-Browser/User Data",
        "BraveSoftware/Brave-Browser",
        "BraveSoftware/Brave-Browser",
    ),
}


class AttachNotEnabled(RuntimeError):
    """The browser isn't exposing a DevTools endpoint; the message says how to enable it."""


def default_user_data_dir(browser: str) -> Path:
    known = KNOWN_BROWSERS[browser]
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / known.windows
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support" / known.mac
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / known.linux


def enable_hint(browser: str | None) -> str:
    known = KNOWN_BROWSERS.get(browser or "chrome", KNOWN_BROWSERS["chrome"])
    return (
        f"open {known.inspect_url} in {known.title}, turn on remote debugging, then try again "
        f"and click Allow when {known.title} asks (needs version 144 or later)"
    )


def port_file(browser: str | None, user_data_dir: str | None) -> Path:
    base = Path(user_data_dir).expanduser() if user_data_dir else default_user_data_dir(browser)
    return base / PORT_FILE


def discover_ws_endpoint(browser: str | None, user_data_dir: str | None = None) -> str:
    """The browser's DevTools WebSocket URL, or AttachNotEnabled with how to enable it."""
    path = port_file(browser, user_data_dir)
    try:
        lines = [ln.strip() for ln in path.read_text("ascii").splitlines() if ln.strip()]
    except FileNotFoundError:
        raise AttachNotEnabled(f"no {PORT_FILE} at {path}: {enable_hint(browser)}") from None
    except OSError as exc:
        raise AttachNotEnabled(f"could not read {path}: {exc}") from exc
    if len(lines) < 2 or not lines[0].isdigit() or not lines[1].startswith("/"):
        raise AttachNotEnabled(f"unexpected contents in {path}: {enable_hint(browser)}")
    port = int(lines[0])
    if not 0 < port < 65536:
        raise AttachNotEnabled(f"invalid port {port} in {path}")
    return f"ws://127.0.0.1:{port}{lines[1]}"
