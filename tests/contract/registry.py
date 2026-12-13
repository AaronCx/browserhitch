"""Registry of backends the contract/parity suite runs against.

Every backend is instantiated against the *same* suite and must pass identically — that parity
is the structural-enforcement spine. Each phase appends a spec here; a spec carries a
``skip_reason()`` so backends whose preconditions aren't met on the current machine (engine not
installed, no CDP target, not macOS for Safari) skip with a clear message instead of failing.

A spec that needs a CDP endpoint (the attach backend) receives one at runtime from the
``cdp_endpoint`` fixture, which spins up a throwaway headless-chromium target — so the attach
code path is genuinely exercised, not merely skipped.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from browserhitch.models import BackendType, Profile


def _detect_launch_engines() -> tuple[dict[str, bool], dict[str, str | None]]:
    """Which Playwright engines are installed, and their executable paths (checked once)."""
    engines = ("chromium", "firefox", "webkit")
    available = dict.fromkeys(engines, False)
    paths: dict[str, str | None] = dict.fromkeys(engines, None)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            for engine in engines:
                try:
                    exe = getattr(p, engine).executable_path
                    if exe and Path(exe).exists():
                        available[engine] = True
                        paths[engine] = exe
                except Exception:
                    pass
    except Exception:
        pass
    return available, paths


ENGINE_AVAILABLE, ENGINE_EXECUTABLES = _detect_launch_engines()


@dataclass(frozen=True)
class BackendSpec:
    """How to build one backend under test, plus whether it can run here.

    ``make_profile`` takes the runtime ``cdp_url`` (used only by CDP-needing specs).
    """

    id: str
    backend_type: BackendType
    engine: str | None = None
    needs_cdp: bool = False
    skip_reason: Callable[[], str | None] = field(default=lambda: None)
    expect_real_session: bool = False
    expect_stealth: bool = False
    expect_headless: bool = True

    def make_profile(self, cdp_url: str | None = None) -> Profile:
        return Profile(
            name=f"contract-{self.id}",
            backend=self.backend_type,
            engine=self.engine,
            cdp_url=cdp_url if self.needs_cdp else None,
            headless=(self.backend_type is not BackendType.SAFARI),
        )


def _launch_spec(engine: str) -> BackendSpec:
    return BackendSpec(
        id=f"playwright_launch[{engine}]",
        backend_type=BackendType.PLAYWRIGHT_LAUNCH,
        engine=engine,
        skip_reason=lambda: (
            None if ENGINE_AVAILABLE.get(engine) else f"playwright {engine} not installed"
        ),
    )


def _camoufox_skip() -> str | None:
    if importlib.util.find_spec("camoufox") is None:
        return "camoufox not installed (optional 'stealth' extra; then run `camoufox fetch`)"
    return None


def _camoucat_skip() -> str | None:
    if importlib.util.find_spec("camoucat") is None:
        return "camoucat not installed (optional 'camoucat' extra; then run `camoucat fetch`)"
    return None


def _patchright_skip() -> str | None:
    if importlib.util.find_spec("patchright") is None:
        return (
            "patchright not installed "
            "(optional 'patchright' extra; then run `patchright install chromium`)"
        )
    return None


def _nodriver_skip() -> str | None:
    if importlib.util.find_spec("nodriver") is None:
        return "nodriver not installed (optional 'nodriver' extra; needs a local Chrome)"
    return None


def _safari_skip() -> str | None:
    if sys.platform != "darwin":
        return "safari requires macOS"
    if importlib.util.find_spec("selenium") is None:
        return "selenium not installed (optional 'safari' extra)"
    # Launching Safari needs a console GUI session + 'Allow Remote Automation', and a failed
    # launch over SSH hangs ~2 min before erroring. Make it explicit opt-in to keep runs fast.
    if not os.environ.get("BROWSERHITCH_TEST_SAFARI"):
        return (
            "set BROWSERHITCH_TEST_SAFARI=1 to run Safari tests "
            "(needs a console GUI session + Safari > Develop > Allow Remote Automation)"
        )
    return None


def _stealth_spec(engine: str, skip_reason: Callable[[], str | None]) -> BackendSpec:
    return BackendSpec(
        id=f"stealth[{engine}]",
        backend_type=BackendType.STEALTH,
        engine=engine,
        skip_reason=skip_reason,
        expect_stealth=True,
    )


def _attach_spec() -> BackendSpec:
    # The throwaway CDP target is a headless chromium, so this needs the chromium binary.
    return BackendSpec(
        id="chromium_attach",
        backend_type=BackendType.CHROMIUM_ATTACH,
        needs_cdp=True,
        skip_reason=lambda: (
            None
            if ENGINE_AVAILABLE.get("chromium")
            else "chromium not installed (needed for the throwaway CDP target)"
        ),
        expect_real_session=True,
    )


def backend_specs() -> list[BackendSpec]:
    """All contract specs available to register. Phases append to this list."""
    specs: list[BackendSpec] = []
    # Phase 1 wired chromium; Phase 3 adds firefox + webkit over the same launch code path.
    # Phase 4 will add stealth, Phase 5 Safari.
    for engine in ("chromium", "firefox", "webkit"):
        specs.append(_launch_spec(engine))
    # Phase 2: attach to a real Chromium session over CDP.
    specs.append(_attach_spec())
    # Phase 4: stealth pair. invisible_playwright is self-contained (needs only firefox);
    # camoufox skips with a reason when its optional package/binary isn't present.
    specs.append(
        _stealth_spec(
            "invisible_playwright",
            lambda: (
                None
                if ENGINE_AVAILABLE.get("firefox")
                else "playwright firefox not installed (needed for invisible_playwright stealth)"
            ),
        )
    )
    specs.append(_stealth_spec("camoufox", _camoufox_skip))
    specs.append(_stealth_spec("camoucat", _camoucat_skip))
    specs.append(_stealth_spec("patchright", _patchright_skip))
    specs.append(_stealth_spec("nodriver", _nodriver_skip))
    # Phase 5: Safari (V2 stretch). macOS-only, never headless, single session.
    specs.append(
        BackendSpec(
            id="safari",
            backend_type=BackendType.SAFARI,
            skip_reason=_safari_skip,
            expect_headless=False,
        )
    )
    return specs
