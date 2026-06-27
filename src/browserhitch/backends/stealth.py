"""``StealthBackend`` — a fresh, fingerprinted identity (NOT your real session).

Two sub-engines behind one interface, so we are never hard-coupled to a single, unstable
stealth tool (build spec constraint #4):

  * **camoufox** (primary, version-pinned): the ``camoufox`` package launches a C++-patched
    Firefox with a generated fingerprint. Requires the optional ``stealth`` extra and a one-time
    ``camoufox fetch``; skips with a clear reason if absent.
  * **invisible_playwright** (alternate, always available): a self-contained, dependency-light
    stealth-patched Playwright Firefox — init scripts strip the automation tells
    (``navigator.webdriver`` etc.). This is the honest hedge that keeps stealth working even when
    Camoufox is mid-breakage.

Both yield a normal Playwright context, so everything downstream (snapshot/refs, interaction,
tabs) is inherited unchanged from the launch backend. ``capabilities()``: ``stealth=True``,
``real_session=False`` — a fresh fingerprinted identity is emphatically not *you*.
"""

from __future__ import annotations

import sys

from browserhitch.backends.playwright_launch import PlaywrightLaunchBackend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.models import STEALTH_ENGINES, BackendType, Profile

# Applied as an init script on the invisible_playwright engine: remove the most common automation
# tells before any page script runs. (Camoufox bakes equivalent evasions into its patched binary.)
STEALTH_INIT_JS = r"""
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
try { delete navigator.__proto__.webdriver; } catch (e) {}
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
if (!window.chrome) { window.chrome = { runtime: {} }; }
"""


class StealthBackend(PlaywrightLaunchBackend):
    """Fresh fingerprinted identity over Camoufox or an invisible_playwright-style Firefox."""

    name = "stealth"

    def __init__(self, snapshot_max_chars: int = 8000) -> None:
        super().__init__(snapshot_max_chars)
        self._camoufox_cm = None

    async def start(self, profile: Profile) -> None:
        engine = profile.engine or "camoufox"
        if engine not in STEALTH_ENGINES:
            raise ValueError(
                f"profile {profile.name!r}: invalid stealth engine {engine!r} "
                f"(valid: {', '.join(sorted(STEALTH_ENGINES))})"
            )
        self._profile = profile
        self._owns_browser = True

        if engine == "camoufox":
            await self._start_camoufox(profile)
        else:
            await self._start_invisible(profile)

        self._context.set_default_timeout(15000)
        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        self._register_tab(page)

    async def _start_camoufox(self, profile: Profile) -> None:
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError as exc:
            raise RuntimeError(
                "camoufox is not installed; install the stealth extra "
                "(uv pip install 'browserhitch[stealth]') and run `camoufox fetch`, "
                "or use the invisible_playwright stealth engine instead"
            ) from exc

        kwargs: dict[str, object] = {"headless": self._camoufox_headless(profile.headless)}
        if profile.fingerprint_os:
            kwargs["os"] = profile.fingerprint_os
        # NOTE: fingerprint_seed is honoured only as far as the pinned Camoufox allows — 0.4.x
        # exposes no deterministic-seed parameter, so a seed is not yet applied to the generated
        # fingerprint. This is documented (README), not silently pretended.
        self._camoufox_cm = AsyncCamoufox(**kwargs)
        self._browser = await self._camoufox_cm.__aenter__()
        self._context = await self._browser.new_context()

    async def _start_invisible(self, profile: Profile) -> None:
        from playwright.async_api import async_playwright

        headless = True if profile.headless == "virtual" else bool(profile.headless)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.firefox.launch(headless=headless)
        self._context = await self._browser.new_context()
        await self._context.add_init_script(STEALTH_INIT_JS)

    async def stop(self) -> None:
        try:
            if self._camoufox_cm is not None:
                await self._camoufox_cm.__aexit__(None, None, None)
            else:
                if self._context is not None:
                    await self._context.close()
                if self._browser is not None:
                    await self._browser.close()
        finally:
            if self._pw is not None:
                await self._pw.stop()
            self._camoufox_cm = None
            self._pw = self._browser = self._context = None
            self._tabs.clear()
            self._active_id = None

    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(
            name="<unstarted>", backend=BackendType.STEALTH, engine="camoufox"
        )
        return capabilities_for_profile(profile)

    @staticmethod
    def _camoufox_headless(headless: bool | str) -> bool | str:
        """Camoufox's "virtual" mode uses an Xvfb display (Linux only); elsewhere use headless."""
        if headless == "virtual":
            return "virtual" if sys.platform.startswith("linux") else True
        return bool(headless)
