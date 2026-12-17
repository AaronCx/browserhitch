"""Preflight checks — fail loud, fail early, with actionable messages.

Run on CLI/MCP startup so a misconfigured environment surfaces a fix-it message rather than an
opaque mid-session crash. Each phase teaches preflight about one more backend's preconditions
(Phase 1: Playwright engines; Phase 2: CDP reachability; Phase 4: Camoufox; Phase 5: Safari).

Important: the Playwright probe uses the *sync* API, so callers must invoke ``preflight`` before
entering an asyncio event loop (the CLI and the MCP ``main()`` both do).
"""

from __future__ import annotations

import importlib.util
import sys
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
            checks.append(_check_stealth(name, profile.engine, profile.headless))
        elif profile.backend is BackendType.EXTENSION_ATTACH:
            from browserhitch.backends.extension_attach import TOKEN_FILE

            paired = profile.extra.get("token") or TOKEN_FILE.exists()
            note = "" if paired else f" (a pairing token is created at {TOKEN_FILE} on first use)"
            checks.append(
                Check(
                    name, True, f"waits for the browserhitch bridge extension in Firefox/Zen{note}"
                )
            )
        elif profile.backend is BackendType.SAFARI_ATTACH:
            checks.append(_check_safari_attach(name, profile))
        elif profile.backend is BackendType.SAFARI:
            checks.append(_check_safari(name))
    return checks


# Stealth engines that need an optional package: engine -> (module, how to install it).
# --inexact so installing one extra does not uninstall the others.
_STEALTH_PACKAGES = {
    "camoufox": ("camoufox", "uv sync --inexact --extra stealth && uv run camoufox fetch"),
    "camoucat": ("camoucat", "uv sync --inexact --extra camoucat && uv run camoucat fetch"),
    "nodriver": ("nodriver", "uv sync --inexact --extra nodriver (and install Chrome)"),
    "patchright": (
        "patchright",
        "uv sync --inexact --extra patchright && uv run patchright install chromium",
    ),
}


def _check_stealth(name: str, engine: str | None, headless: bool | str = False) -> Check:
    """Report a missing optional package now; the browser binary itself is verified on start."""
    package = _STEALTH_PACKAGES.get(engine or "")
    if package and importlib.util.find_spec(package[0]) is None:
        return Check(name, False, f"{package[0]} not installed — run `{package[1]}`")
    detail = f"stealth ({engine}) — verified lazily on start"
    # "virtual" is a headed browser on an Xvfb display for the Camoufox-family engines on Linux;
    # everywhere else the backends fall back to a plain headless launch.
    virtual_is_headed = (
        headless == "virtual" and engine in ("camoufox", "camoucat") and sys.platform == "linux"
    )
    if headless and not virtual_is_headed:
        detail += "; note: headless is easy for bot detectors to spot, set headless = false"
    return Check(name, True, detail)


def _check_safari_attach(name: str, profile) -> Check:  # noqa: ANN001 - a Profile
    """Not probed (that would touch the user's Safari); say what it needs."""
    import platform

    host = profile.extra.get("ssh_host")
    if not host and platform.system() != "Darwin":
        return Check(
            name, False, "safari_attach needs macOS, or ssh_host = 'user@mac' to drive a Mac"
        )
    where = f"over SSH ({host})" if host else "on this Mac"
    return Check(
        name,
        True,
        f"drives your Safari {where}; needs Safari > Settings > Developer > "
        "'Allow JavaScript from Apple Events' — checked on start",
    )


def _check_safari(name: str) -> Check:
    """Safari preconditions. We never auto-enable; we print the exact steps (build spec §9)."""
    import platform

    if platform.system() != "Darwin":
        return Check(name, False, "safari requires macOS")
    if importlib.util.find_spec("selenium") is None:
        return Check(name, False, "selenium not installed — install the 'safari' extra")
    # 'Allow Remote Automation' can't be probed without launching; surface the enablement steps.
    steps = (
        "ensure Safari automation is enabled: run `safaridriver --enable` once (sudo), then turn "
        "on Safari > Develop > Allow Remote Automation"
    )
    return Check(name, True, f"macOS detected; {steps}")


def _check_chromium_attach(name: str, profile) -> Check:  # noqa: ANN001 - profile is a Profile
    """Probe the CDP endpoint with a real /json/version handshake (not just an open port).

    For the user's running browser (``browser`` / ``user_data_dir``), only check that it has
    written its DevToolsActivePort: connecting would make the browser show its permission prompt
    every time preflight runs.
    """
    if not profile.cdp_url:
        from browserhitch.attach_discovery import (
            AttachNotEnabled,
            discover_ws_endpoint,
        )

        browser = profile.extra.get("browser")
        try:
            endpoint = discover_ws_endpoint(browser, profile.user_data_dir)
        except AttachNotEnabled as exc:
            return Check(name, False, str(exc))
        return Check(
            name,
            True,
            f"remote debugging is on ({endpoint}); the browser will ask "
            "you to allow the connection",
        )
    import json
    import urllib.request

    cdp = (profile.cdp_url or "").rstrip("/")
    hint = profile.launch_hint or f"launch a browser with a remote-debugging port at {cdp}"
    try:
        with urllib.request.urlopen(f"{cdp}/json/version", timeout=1.0) as resp:
            info = json.loads(resp.read().decode("utf-8", "replace"))
        browser = info.get("Browser", "an unknown browser")
        return Check(name, True, f"CDP endpoint live at {cdp} ({browser})")
    except Exception:
        return Check(name, False, f"CDP endpoint {cdp} unreachable — {hint}")


def format_report(checks: list[Check]) -> str:
    return "\n".join(c.render() for c in checks)
