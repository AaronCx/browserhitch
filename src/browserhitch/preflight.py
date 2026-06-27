"""Preflight checks — fail loud, fail early, with actionable messages.

Run on CLI/MCP startup so a misconfigured environment surfaces a fix-it message rather than an
opaque mid-session crash. Each phase teaches preflight about one more backend's preconditions
(Phase 1: Playwright engines; Phase 2: CDP reachability; Phase 4: Camoufox; Phase 5: Safari).

Important: the Playwright probe uses the *sync* API, so callers must invoke ``preflight`` before
entering an asyncio event loop (the CLI and the MCP ``main()`` both do).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from browserhitch.models import BackendType
from browserhitch.profiles import Config


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str

    def render(self) -> str:
        mark = "ok  " if self.ok else "FAIL"
        return f"[{mark}] {self.name}: {self.detail}"


def _launch_engine_paths() -> dict[str, str | None]:
    """Map each Playwright engine to its executable path (None if unavailable)."""
    engines = ("chromium", "firefox", "webkit")
    paths: dict[str, str | None] = dict.fromkeys(engines, None)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            for engine in engines:
                try:
                    exe = getattr(p, engine).executable_path
                    paths[engine] = exe if exe and Path(exe).exists() else None
                except Exception:
                    paths[engine] = None
    except Exception:
        pass
    return paths


def preflight(config: Config) -> list[Check]:
    """Check every configured profile's preconditions and return per-profile results."""
    checks: list[Check] = []
    engine_paths = _launch_engine_paths()

    for name, profile in config.profiles.items():
        if profile.backend is BackendType.PLAYWRIGHT_LAUNCH:
            engine = profile.engine or "chromium"
            if engine_paths.get(engine):
                checks.append(Check(name, True, f"playwright {engine} installed"))
            else:
                checks.append(
                    Check(
                        name,
                        False,
                        f"playwright {engine} not installed — run `playwright install {engine}`",
                    )
                )
        elif profile.backend is BackendType.CHROMIUM_ATTACH:
            checks.append(_check_chromium_attach(name, profile))
        elif profile.backend is BackendType.STEALTH:
            checks.append(
                Check(name, True, f"stealth ({profile.engine}) — verified lazily on start")
            )
        elif profile.backend is BackendType.SAFARI:
            checks.append(Check(name, True, "safari — verified lazily on start (macOS only)"))
    return checks


def _check_chromium_attach(name: str, profile) -> Check:  # noqa: ANN001 - profile is a Profile
    """Probe the CDP endpoint's TCP reachability (full version-handshake check is Phase 2)."""
    import socket
    from urllib.parse import urlparse

    cdp = profile.cdp_url or ""
    parsed = urlparse(cdp)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9222
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return Check(name, True, f"CDP endpoint reachable at {host}:{port}")
    except OSError:
        hint = profile.launch_hint or f"launch a browser with --remote-debugging-port={port}"
        return Check(name, False, f"CDP endpoint {host}:{port} unreachable — {hint}")


def format_report(checks: list[Check]) -> str:
    return "\n".join(c.render() for c in checks)
