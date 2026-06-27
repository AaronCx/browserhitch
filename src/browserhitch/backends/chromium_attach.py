"""``ChromiumAttachBackend`` — the headline "act as me" capability.

Connects (over CDP) to a Chromium-family browser the *user* launched with
``--remote-debugging-port``, and drives the user's **real, logged-in context** — the only
backend with the user's cookies/session. ``capabilities().real_session`` is True here and
nowhere else.

Everything after connection (snapshot/refs, navigation, interaction, tabs) is identical to the
launch backend, so this subclasses :class:`PlaywrightLaunchBackend` and overrides only how the
session is established and torn down: it attaches to the existing default context rather than
creating a fresh one, and it never closes the user's browser on stop — it just disconnects.
"""

from __future__ import annotations

from browserhitch.backends.playwright_launch import PlaywrightLaunchBackend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.models import BackendType, Profile


class ChromiumAttachBackend(PlaywrightLaunchBackend):
    """Attach to a user-launched Chromium-family browser over CDP."""

    name = "chromium_attach"

    async def start(self, profile: Profile) -> None:
        from playwright.async_api import async_playwright

        if not profile.cdp_url:
            raise ValueError(
                f"profile {profile.name!r}: chromium_attach requires a cdp_url "
                f"(e.g. http://127.0.0.1:9222)"
            )
        self._profile = profile
        self._owns_browser = False  # the user owns this browser; never close it on stop

        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(profile.cdp_url)
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
            hint = profile.launch_hint or (
                f"start a Chromium browser with a remote-debugging port at {profile.cdp_url}"
            )
            raise RuntimeError(
                f"could not connect to CDP endpoint {profile.cdp_url}: {exc}. {hint}"
            ) from exc

        # Attach to the EXISTING default context — that is where the real cookies/session live.
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else await self._browser.new_context()
        self._context.set_default_timeout(15000)

        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        self._register_tab(page)

    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(
            name="<unstarted>",
            backend=BackendType.CHROMIUM_ATTACH,
            cdp_url="http://127.0.0.1:9222",
        )
        return capabilities_for_profile(profile)
