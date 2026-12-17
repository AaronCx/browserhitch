"""``ChromiumAttachBackend`` — the headline "act as me" capability.

Connects over CDP to a Chromium-family browser the *user* is running and drives the user's
**real, logged-in context**. ``capabilities().real_session`` is True here and on the other attach
backends (``safari_attach``, ``extension_attach``), and nowhere else.

Two ways to reach the browser:

* ``browser = "chrome" | "edge" | "brave"`` (or ``user_data_dir``): attach to the user's normal,
  already-running browser. The user enables remote debugging once at ``chrome://inspect/
  #remote-debugging`` (Chrome 144+) and approves the browser's prompt; the endpoint is read from
  the ``DevToolsActivePort`` file (see :mod:`browserhitch.attach_discovery`).
* ``cdp_url``: a browser launched with ``--remote-debugging-port`` (since Chrome 136 that needs a
  separate ``--user-data-dir``, so it's a dedicated profile, not the user's default one).

Because this is the user's own browser, the agent works only in **tabs it opened** (plus popups
those tabs open): it never takes over or lists the user's tabs, and it never closes the browser
on stop — it just disconnects.

Everything after connection (snapshot/refs, navigation, interaction) is inherited from the launch
backend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from browserhitch.attach_discovery import AttachNotEnabled, discover_ws_endpoint, enable_hint
from browserhitch.backends.playwright_launch import PlaywrightLaunchBackend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.models import BackendType, Profile

if TYPE_CHECKING:
    from playwright.async_api import Page


class ChromiumAttachBackend(PlaywrightLaunchBackend):
    """Attach to a user-run Chromium-family browser over CDP, working only in its own tabs."""

    name = "chromium_attach"

    async def start(self, profile: Profile) -> None:
        from playwright.async_api import async_playwright

        browser_kind = profile.extra.get("browser")
        if profile.cdp_url:
            endpoint = profile.cdp_url
            hint = profile.launch_hint or (
                f"start a Chromium browser with a remote-debugging port at {profile.cdp_url}"
            )
        elif browser_kind or profile.user_data_dir:
            endpoint = discover_ws_endpoint(browser_kind, profile.user_data_dir)
            hint = profile.launch_hint or enable_hint(browser_kind)
        else:
            raise ValueError(
                f"profile {profile.name!r}: chromium_attach needs 'browser' (chrome, edge, brave) "
                f"or a 'cdp_url' (e.g. http://127.0.0.1:9222)"
            )
        self._profile = profile
        self._owns_browser = False  # the user owns this browser; never close it on stop

        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
            # A stale DevToolsActivePort (browser restarted with debugging off) or a refused
            # permission prompt both end up here; the hint says how to (re)enable it.
            raise AttachNotEnabled(f"could not connect to {endpoint}: {exc}. {hint}") from exc

        # The EXISTING default context is where the real cookies/session live.
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else await self._browser.new_context()
        self._context.set_default_timeout(15000)
        # Work in a tab of our own; the user's tabs are never touched.
        self._register_tab(await self._context.new_page())

    def _register_tab(self, page: Page, *, activate: bool = True) -> str:
        tab_id = super()._register_tab(page, activate=activate)
        # Popups opened by an agent tab (target=_blank, window.open) belong to the agent too.
        page.on("popup", lambda popup: self._register_tab(popup, activate=False))
        return tab_id

    def _reconcile_tabs(self) -> None:
        """Drop closed agent tabs. Unlike the launch backend, never adopt other context pages:
        in a real session those are the user's own tabs."""
        for tab_id, page in list(self._tabs.items()):
            if page.is_closed():
                del self._tabs[tab_id]
        if self._active_id not in self._tabs:
            self._active_id = next(iter(self._tabs), None)

    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(
            name="<unstarted>",
            backend=BackendType.CHROMIUM_ATTACH,
            cdp_url="http://127.0.0.1:9222",
        )
        return capabilities_for_profile(profile)
