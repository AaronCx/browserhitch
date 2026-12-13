"""Stealth posture: the stealth backend must look less automated than a plain launch.

The spec's acceptance check — a ``navigator.webdriver``-style probe confirms the stealth posture
differs from the plain launch backend. A vanilla Playwright Firefox advertises
``navigator.webdriver === true`` (trivially detectable); the stealth engines must not.
"""

from __future__ import annotations

import importlib.util

import pytest

from browserhitch.backends.factory import create_backend
from browserhitch.models import BackendType, Profile

from .registry import ENGINE_AVAILABLE


async def _webdriver_flag(backend_type: BackendType, engine: str, base: str):
    profile = Profile(
        name=f"wd-{engine}",
        backend=backend_type,
        engine=engine,
        headless=True,
    )
    backend = create_backend(profile)
    try:
        await backend.start(profile)
    except Exception as exc:  # pragma: no cover - environment dependent
        await backend.stop()
        pytest.skip(f"{engine}: cannot start backend: {exc}")
    try:
        await backend.goto(f"{base}/index.html")
        return await backend.eval_js("() => navigator.webdriver")
    finally:
        await backend.stop()


@pytest.mark.asyncio
async def test_plain_launch_exposes_webdriver(fixture_server: str) -> None:
    if not ENGINE_AVAILABLE.get("firefox"):
        pytest.skip("firefox not installed")
    flag = await _webdriver_flag(BackendType.PLAYWRIGHT_LAUNCH, "firefox", fixture_server)
    assert flag is True  # plain automation is detectable — this is the baseline we improve on


@pytest.mark.asyncio
async def test_invisible_playwright_hides_webdriver(fixture_server: str) -> None:
    if not ENGINE_AVAILABLE.get("firefox"):
        pytest.skip("firefox not installed")
    flag = await _webdriver_flag(BackendType.STEALTH, "invisible_playwright", fixture_server)
    assert not flag  # stealth posture differs from the plain launch


@pytest.mark.asyncio
async def test_camoufox_hides_webdriver(fixture_server: str) -> None:
    if importlib.util.find_spec("camoufox") is None:
        pytest.skip("camoufox not installed (optional 'stealth' extra)")
    flag = await _webdriver_flag(BackendType.STEALTH, "camoufox", fixture_server)
    assert not flag


@pytest.mark.asyncio
async def test_camoucat_hides_webdriver(fixture_server: str) -> None:
    if importlib.util.find_spec("camoucat") is None:
        pytest.skip("camoucat not installed (optional 'camoucat' extra)")
    flag = await _webdriver_flag(BackendType.STEALTH, "camoucat", fixture_server)
    assert not flag


@pytest.mark.asyncio
async def test_plain_chromium_launch_exposes_webdriver(fixture_server: str) -> None:
    if not ENGINE_AVAILABLE.get("chromium"):
        pytest.skip("chromium not installed")
    flag = await _webdriver_flag(BackendType.PLAYWRIGHT_LAUNCH, "chromium", fixture_server)
    assert flag is True  # the Chromium baseline that patchright must improve on


@pytest.mark.asyncio
async def test_patchright_hides_webdriver(fixture_server: str) -> None:
    if importlib.util.find_spec("patchright") is None:
        pytest.skip("patchright not installed (optional 'patchright' extra)")
    flag = await _webdriver_flag(BackendType.STEALTH, "patchright", fixture_server)
    assert not flag


@pytest.mark.asyncio
async def test_nodriver_hides_webdriver(fixture_server: str) -> None:
    if importlib.util.find_spec("nodriver") is None:
        pytest.skip("nodriver not installed (optional 'nodriver' extra)")
    flag = await _webdriver_flag(BackendType.STEALTH, "nodriver", fixture_server)
    assert not flag


def test_stealth_capabilities_are_honest() -> None:
    from browserhitch.capabilities import capabilities_for_profile

    for engine in ("camoufox", "camoucat", "invisible_playwright", "nodriver", "patchright"):
        caps = capabilities_for_profile(
            Profile(name="s", backend=BackendType.STEALTH, engine=engine)
        )
        assert caps.stealth is True
        assert caps.real_session is False  # a fresh fingerprinted identity is not you
