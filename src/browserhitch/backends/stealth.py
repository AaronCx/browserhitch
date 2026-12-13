"""``StealthBackend`` — a fresh, fingerprinted identity (NOT your real session).

Several sub-engines behind one interface, so we are never hard-coupled to a single, unstable
stealth tool (build spec constraint #4):

  * **camoufox** (primary, version-pinned): the ``camoufox`` package launches a C++-patched
    Firefox with a generated fingerprint. Requires the optional ``stealth`` extra and a one-time
    ``camoufox fetch``; skips with a clear reason if absent.
  * **camoucat**: Camoufox's renamed successor (``camoucat`` package, same launcher API, its own
    patched Firefox build). Optional ``camoucat`` extra plus a one-time ``camoucat fetch``.
  * **patchright**: a patched drop-in Playwright whose Chromium driver removes the CDP
    automation leaks (``Runtime.enable``, ``navigator.webdriver``…). Optional ``patchright``
    extra plus ``patchright install chromium``. It is undetected automation, not a spoofed
    fingerprint, and it is Chromium, so it is the stealth engine to pick for Chromium-only sites.
  * **invisible_playwright** (alternate, always available): a self-contained, dependency-light
    stealth-patched Playwright Firefox — init scripts strip the automation tells
    (``navigator.webdriver`` etc.). This is the honest hedge that keeps stealth working even when
    Camoufox is mid-breakage.

All yield a normal Playwright context, so everything downstream (snapshot/refs, interaction,
tabs) is inherited unchanged from the launch backend. ``capabilities()``: ``stealth=True``,
``real_session=False`` — a fresh fingerprinted identity is emphatically not *you*.
"""

from __future__ import annotations

import contextlib
import importlib
import sys
from collections.abc import Iterable
from typing import Any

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


# The modules each engine's start() imports lazily. Some pull in native extensions (camoucat ->
# numpy), which a host process may need to load early; see preload_engines().
_ENGINE_MODULES = {
    "camoufox": "camoufox.async_api",
    "camoucat": "camoucat",
    "nodriver": "nodriver",
    "patchright": "patchright.async_api",
}


def preload_engines(engines: Iterable[str | None]) -> None:
    """Import the launcher modules for these stealth engines now rather than on first start().

    A missing optional package is skipped here: start() reports it with an actionable message.
    """
    for engine in set(engines):
        module = _ENGINE_MODULES.get(engine or "")
        if module:
            with contextlib.suppress(ImportError):
                importlib.import_module(module)


class StealthBackend(PlaywrightLaunchBackend):
    """Fresh stealth identity over Camoufox, Camoucat, Patchright, or invisible_playwright."""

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
        elif engine == "camoucat":
            await self._start_camoucat(profile)
        elif engine == "patchright":
            await self._start_patchright(profile)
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

        # NOTE: fingerprint_seed is honoured only as far as the pinned Camoufox allows — 0.4.x
        # exposes no deterministic-seed parameter, so a seed is not yet applied to the generated
        # fingerprint. This is documented (README), not silently pretended.
        await self._enter_camou_launcher(AsyncCamoufox, profile)

    async def _start_camoucat(self, profile: Profile) -> None:
        try:
            from camoucat import AsyncCamoucat
        except ImportError as exc:
            raise RuntimeError(
                "camoucat is not installed; install the camoucat extra "
                "(uv sync --extra camoucat) and run `camoucat fetch`, "
                "or use another stealth engine"
            ) from exc
        # Same launcher API as Camoufox (it is the renamed successor), so the same kwargs apply;
        # fingerprint_seed is likewise not applied. main_world_eval lets eval_js reach the page's
        # own globals (see eval_js below).
        await self._enter_camou_launcher(AsyncCamoucat, profile, main_world_eval=True)

    async def _enter_camou_launcher(
        self,
        launcher_cls,  # noqa: ANN001
        profile: Profile,
        **extra: object,
    ) -> None:
        kwargs: dict[str, object] = {
            "headless": self._camoufox_headless(profile.headless),
            **extra,
        }
        if profile.fingerprint_os:
            kwargs["os"] = profile.fingerprint_os
        self._camoufox_cm = launcher_cls(**kwargs)
        self._browser = await self._camoufox_cm.__aenter__()
        self._context = await self._browser.new_context()

    async def _start_patchright(self, profile: Profile) -> None:
        try:
            from patchright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "patchright is not installed; install the patchright extra "
                "(uv sync --extra patchright) and run `patchright install chromium`, "
                "or use another stealth engine"
            ) from exc

        headless = True if profile.headless == "virtual" else bool(profile.headless)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=headless)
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

    async def eval_js(self, script: str) -> Any:
        """Evaluate in the page's own JS world, as the contract promises.

        Camoucat and Patchright evaluate in an isolated world by default (it hides the automation
        from page scripts), where page globals are invisible. The agent's escape hatch must see
        what the page sees, so it opts into the main world; snapshot/annotate stay isolated, since
        they only touch DOM attributes that both worlds share. Main-world evaluation is visible
        to the page, which is the trade-off of using this escape hatch on a stealth profile.
        """
        engine = self._profile.engine if self._profile else None
        if engine == "patchright":
            self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
            return await self._page().evaluate(script, isolated_context=False)
        if engine == "camoucat":
            self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
            return await self._page().evaluate("mw:" + script)
        return await super().eval_js(script)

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
