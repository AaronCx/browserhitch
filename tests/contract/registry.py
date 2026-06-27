"""Registry of backends the contract/parity suite runs against.

Every backend is instantiated against the *same* suite and must pass identically — that parity
is the structural-enforcement spine. Each phase appends a spec here; a spec carries a
``skip_reason()`` so backends whose preconditions aren't met on the current machine (engine not
installed, no live CDP endpoint, not macOS for Safari) skip with a clear message instead of
failing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from browserhitch.backends.base import Backend
from browserhitch.backends.factory import create_backend
from browserhitch.models import BackendType, Profile


def _detect_launch_engines() -> dict[str, bool]:
    """Which Playwright engines have their browser binary installed (checked once, no loop)."""
    engines = ("chromium", "firefox", "webkit")
    available = dict.fromkeys(engines, False)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            for engine in engines:
                try:
                    exe = getattr(p, engine).executable_path
                    available[engine] = bool(exe) and Path(exe).exists()
                except Exception:
                    available[engine] = False
    except Exception:
        pass
    return available


ENGINE_AVAILABLE = _detect_launch_engines()


@dataclass(frozen=True)
class BackendSpec:
    """How to build one backend under test, plus whether it can run here."""

    id: str
    make_profile: Callable[[], Profile]
    skip_reason: Callable[[], str | None]
    # Expectations the parity suite asserts about capabilities() (encodes the honesty rules).
    expect_real_session: bool = False
    expect_stealth: bool = False
    expect_headless: bool = True

    def make_backend(self) -> Backend:
        return create_backend(self.make_profile())


def _launch_spec(engine: str) -> BackendSpec:
    return BackendSpec(
        id=f"playwright_launch[{engine}]",
        make_profile=lambda: Profile(
            name=f"contract-{engine}",
            backend=BackendType.PLAYWRIGHT_LAUNCH,
            engine=engine,
            headless=True,
        ),
        skip_reason=lambda: (
            None if ENGINE_AVAILABLE.get(engine) else f"playwright {engine} not installed"
        ),
    )


def backend_specs() -> list[BackendSpec]:
    """All contract specs available to register. Phases append to this list."""
    specs: list[BackendSpec] = []
    # Phase 1 wires the chromium launch engine. Phase 3 appends firefox + webkit (same code
    # path), Phase 2 the attach backend, Phase 4 stealth, Phase 5 Safari.
    specs.append(_launch_spec("chromium"))
    return specs
