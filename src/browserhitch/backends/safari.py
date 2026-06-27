"""``SafariBackend`` — real desktop Safari via safaridriver (V2 stretch).

A different substrate from the Playwright backends: safaridriver speaks WebDriver, driven here
through Selenium (synchronous, so each call is wrapped onto a thread to satisfy the async
contract). The agent-facing surface is unchanged — crucially, the **same** ``SNAPSHOT_JS`` runs
via ``execute_script``, so Safari produces the identical ref-keyed snapshot as every other engine.

Hard limits (build spec §2), encoded in ``capabilities()`` — never config:
  * **macOS-only**, **no headless** (a visible window is required),
  * **single concurrent session**,
  * **not your real session**: safaridriver spawns an isolated automation session and will not
    attach to your signed-in Safari, by Apple's design. ``real_session`` is forced False here.
"""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

from browserhitch.backends.base import Backend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.snapshot import SNAPSHOT_JS, build_snapshot, ref_selector

if TYPE_CHECKING:
    from selenium.webdriver import Safari as SafariDriver

# Selenium executes a script body; wrap our Playwright-style arrow function and call it.
_SNAPSHOT_EXEC = f"return ({SNAPSHOT_JS})();"

# Common key names → Selenium Keys attribute, for press().
_KEYMAP = {
    "enter": "ENTER",
    "return": "ENTER",
    "tab": "TAB",
    "escape": "ESCAPE",
    "esc": "ESCAPE",
    "backspace": "BACK_SPACE",
    "delete": "DELETE",
    "arrowup": "ARROW_UP",
    "arrowdown": "ARROW_DOWN",
    "arrowleft": "ARROW_LEFT",
    "arrowright": "ARROW_RIGHT",
    "space": "SPACE",
    "home": "HOME",
    "end": "END",
}


class SafariBackend(Backend):
    """Drive real desktop Safari over safaridriver/Selenium (macOS-only, single session)."""

    name = "safari"

    def __init__(self, snapshot_max_chars: int = 8000) -> None:
        self._snapshot_max_chars = snapshot_max_chars
        self._profile: Profile | None = None
        self._driver: SafariDriver | None = None
        self._tabs: dict[str, str] = {}  # tab_id -> window handle
        self._active_id: str | None = None
        self._tab_counter = 0

    # ------------------------------------------------------------------ lifecycle
    async def start(self, profile: Profile) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("the safari backend requires macOS")
        try:
            from selenium import webdriver
        except ImportError as exc:
            raise RuntimeError(
                "selenium is not installed; install the safari extra "
                "(uv pip install 'browserhitch[safari]')"
            ) from exc

        self._profile = profile
        self._driver = await asyncio.to_thread(webdriver.Safari)
        handle = await asyncio.to_thread(lambda: self._driver.current_window_handle)
        self._register_tab(handle)

    async def stop(self) -> None:
        driver = self._driver
        self._driver = None
        self._tabs.clear()
        self._active_id = None
        if driver is not None:
            await asyncio.to_thread(driver.quit)

    # ----------------------------------------------------------------- navigation
    async def goto(self, url: str) -> PageInfo:
        await self._call(lambda d: d.get(url))
        return await self.page_info()

    async def back(self) -> PageInfo:
        await self._call(lambda d: d.back())
        return await self.page_info()

    async def forward(self) -> PageInfo:
        await self._call(lambda d: d.forward())
        return await self.page_info()

    async def reload(self) -> PageInfo:
        await self._call(lambda d: d.refresh())
        return await self.page_info()

    # ----------------------------------------------------------------- observation
    async def snapshot(self) -> Snapshot:
        raw_nodes = await self._call(lambda d: d.execute_script(_SNAPSHOT_EXEC))
        info = await self.page_info()
        return build_snapshot(info.url, info.title, raw_nodes or [], self._snapshot_max_chars)

    async def read_text(self) -> str:
        script = "return document.body ? document.body.innerText : '';"
        return await self._call(lambda d: d.execute_script(script)) or ""

    async def page_info(self) -> PageInfo:
        def _info(d: SafariDriver) -> PageInfo:
            ready = d.execute_script("return document.readyState")
            return PageInfo(url=d.current_url, title=d.title, ready_state=str(ready))

        return await self._call(_info)

    # ----------------------------------------------------------------- interaction
    async def click(self, ref: str) -> None:
        await self._call(lambda d: self._element(d, ref).click())

    async def type(self, ref: str, text: str) -> None:
        await self._call(lambda d: self._element(d, ref).send_keys(text))

    async def fill(self, ref: str, text: str) -> None:
        def _fill(d: SafariDriver) -> None:
            el = self._element(d, ref)
            el.clear()
            el.send_keys(text)

        await self._call(_fill)

    async def press(self, keys: str) -> None:
        from selenium.webdriver.common.keys import Keys

        token = keys.strip()
        resolved = getattr(Keys, _KEYMAP.get(token.lower(), ""), token)

        def _press(d: SafariDriver) -> None:
            from selenium.webdriver import ActionChains

            ActionChains(d).send_keys(resolved).perform()

        await self._call(_press)

    async def select(self, ref: str, value: str) -> None:
        def _select(d: SafariDriver) -> None:
            from selenium.webdriver.support.ui import Select

            Select(self._element(d, ref)).select_by_value(value)

        await self._call(_select)

    # ------------------------------------------------------- escape hatches / optional
    async def eval_js(self, script: str) -> Any:
        self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
        return await self._call(lambda d: d.execute_script(f"return ({script})();"))

    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        if annotated:
            self._require(
                self.capabilities().annotated_screenshots,
                "annotated_screenshots",
                "annotated screenshots need the chromium CDP path",
            )
        if ref is not None:
            return await self._call(lambda d: self._element(d, ref).screenshot_as_png)
        return await self._call(lambda d: d.get_screenshot_as_png())

    # ----------------------------------------------------------------------- tabs
    async def tabs(self) -> list[TabInfo]:
        def _collect(d: SafariDriver) -> list[TabInfo]:
            self._reconcile_tabs(d)
            current = d.current_window_handle
            result: list[TabInfo] = []
            for tab_id, handle in self._tabs.items():
                d.switch_to.window(handle)
                result.append(
                    TabInfo(
                        tab_id=tab_id,
                        url=d.current_url,
                        title=d.title,
                        active=(tab_id == self._active_id),
                    )
                )
            d.switch_to.window(current)
            return result

        return await self._call(_collect)

    async def new_tab(self, url: str | None = None) -> TabInfo:
        def _open(d: SafariDriver) -> TabInfo:
            d.switch_to.new_window("tab")
            handle = d.current_window_handle
            tab_id = self._register_tab(handle)
            if url:
                d.get(url)
            return TabInfo(tab_id=tab_id, url=d.current_url, title=d.title, active=True)

        return await self._call(_open)

    async def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        await self._call(lambda d: d.switch_to.window(self._tabs[tab_id]))
        self._active_id = tab_id

    async def close_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        was_active = self._active_id == tab_id

        def _close(d: SafariDriver) -> None:
            d.switch_to.window(self._tabs[tab_id])
            d.close()
            del self._tabs[tab_id]
            # Leave the driver focused on the ACTIVE tab — not just "some remaining window" —
            # so a subsequent op doesn't operate on the wrong tab.
            if was_active:
                target = next(iter(self._tabs.values()), None)
            else:
                target = self._tabs.get(self._active_id)
            if target is not None:
                d.switch_to.window(target)

        await self._call(_close)
        if was_active:
            self._active_id = next(iter(self._tabs), None)

    # ------------------------------------------------------------------ introspection
    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(
            name="<unstarted>", backend=BackendType.SAFARI, headless=False
        )
        return capabilities_for_profile(profile)

    # --------------------------------------------------------------------- helpers
    def _register_tab(self, handle: str, *, activate: bool = True) -> str:
        self._tab_counter += 1
        tab_id = f"t{self._tab_counter}"
        self._tabs[tab_id] = handle
        if activate:
            self._active_id = tab_id
        return tab_id

    def _reconcile_tabs(self, driver: SafariDriver) -> None:
        # Adopt site-opened windows without changing the active tab (a read-only tabs() call
        # must not redirect subsequent ops to a popup).
        known = set(self._tabs.values())
        for handle in driver.window_handles:
            if handle not in known:
                self._register_tab(handle, activate=False)
        live = set(driver.window_handles)
        for tab_id, handle in list(self._tabs.items()):
            if handle not in live:
                del self._tabs[tab_id]
        if self._active_id not in self._tabs:
            self._active_id = next(iter(self._tabs), None)

    def _element(self, driver: SafariDriver, ref: str):
        from selenium.webdriver.common.by import By

        matches = driver.find_elements(By.CSS_SELECTOR, ref_selector(ref))
        if not matches:
            # Same clear failure as the Playwright backends, not a raw NoSuchElementException.
            raise ValueError(
                f"ref {ref!r} is not on the current page; call snapshot() first "
                f"(refs are assigned by snapshot and become stale after navigation)"
            )
        return matches[0]

    async def _call(self, fn):
        if self._driver is None:
            raise RuntimeError("safari backend not started; call start(profile) first")
        return await asyncio.to_thread(fn, self._driver)
