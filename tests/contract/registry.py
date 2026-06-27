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
    return specs
