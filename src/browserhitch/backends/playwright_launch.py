"""``PlaywrightLaunchBackend`` — fresh Playwright-launched browser sessions.

The broadest, easiest backend and the one that gets browserhitch end-to-end green. Playwright
launches a brand-new Chromium/Firefox/WebKit (engine-selectable), so there is no real login
state — ``capabilities().real_session`` is always False. Phase 1 exercises chromium; Phase 3
flips the engine to firefox/webkit with no other change (the snapshot/ref contract is identical
across engines by construction — see ``snapshot.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from browserhitch.backends.base import Backend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.dom_js import SCROLL_JS, SETTLE_JS
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.snapshot import SNAPSHOT_JS, build_snapshot, normalize_ref, ref_selector

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright

DEFAULT_SNAPSHOT_MAX_CHARS = 8000
_NAV_WAIT = "domcontentloaded"

# JS that draws labelled overlay boxes on every tagged element, for annotated screenshots.
_ANNOTATE_JS = r"""
() => {
  const layer = document.createElement('div');
  layer.id = '__bh_annotate';
  layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
  document.querySelectorAll('[data-bh-ref]').forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return;
    const box = document.createElement('div');
    box.style.cssText = 'position:absolute;border:1px solid #e11;'
      + 'left:' + r.left + 'px;top:' + r.top + 'px;'
      + 'width:' + r.width + 'px;height:' + r.height + 'px;';
    const tag = document.createElement('span');
    tag.textContent = '@' + el.getAttribute('data-bh-ref');
    tag.style.cssText = 'position:absolute;top:-12px;left:0;font:10px monospace;'
      + 'background:#e11;color:#fff;padding:0 2px;';
    box.appendChild(tag);
    layer.appendChild(box);
  });
  document.documentElement.appendChild(layer);
}
"""


async def _click_to_focus(locator) -> None:  # noqa: ANN001 - a Playwright Locator
    """Click a field before typing, as a person would: some pages only accept input after a
    real click (focus alone, or fill(), leaves them empty). Best effort: a field that can't be
    clicked (covered, say) is still typed into via focus."""
    with contextlib.suppress(Exception):
        await locator.click(timeout=3000)


def _origin(url: str) -> str:
    """scheme://host[:port] for http(s) URLs; '' for about:, data:, blob: (same-origin frames)."""
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else ""


def _stale_ref_message(ref: str | None) -> str:
    return (
        f"ref {ref!r} is not on the current page; call snapshot() first "
        f"(refs are assigned by snapshot and become stale after navigation)"
    )


_DEANNOTATE_JS = "() => { const l = document.getElementById('__bh_annotate'); if (l) l.remove(); }"


class PlaywrightLaunchBackend(Backend):
    """Fresh-session backend over a Playwright-launched browser engine."""

    name = "playwright_launch"

    def __init__(self, snapshot_max_chars: int = DEFAULT_SNAPSHOT_MAX_CHARS) -> None:
        self._snapshot_max_chars = snapshot_max_chars
        self._profile: Profile | None = None
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._tabs: dict[str, Page] = {}
        self._active_id: str | None = None
        self._tab_counter = 0
        # Launch owns the browser it started and tears it down. Attach connects to a browser
        # the user owns, so it must NOT close the context/browser on stop (see ChromiumAttach).
        self._owns_browser = True

    # ------------------------------------------------------------------ lifecycle
    async def start(self, profile: Profile) -> None:
        from playwright.async_api import async_playwright

        self._profile = profile
        engine = profile.engine or "chromium"
        headless = bool(profile.headless)
        self._pw = await async_playwright().start()
        launcher = getattr(self._pw, engine)

        if profile.persistent and profile.user_data_dir:
            from pathlib import Path

            user_dir = Path(profile.user_data_dir).expanduser()
            user_dir.mkdir(parents=True, exist_ok=True)
            self._context = await launcher.launch_persistent_context(
                str(user_dir), headless=headless
            )
            self._browser = None
        else:
            self._browser = await launcher.launch(headless=headless)
            self._context = await self._browser.new_context()

        # Keep action waits bounded so a stuck interaction surfaces quickly to the agent.
        self._context.set_default_timeout(15000)
        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        self._register_tab(page)

    async def stop(self) -> None:
        try:
            # Only close the context when we own the browser; for an attached real session,
            # closing it would shut the user's tabs. Closing the browser handle on a CDP
            # connection merely disconnects Playwright — it does not kill the user's browser.
            if self._owns_browser and self._context is not None:
                await self._context.close()
            if self._browser is not None:
                await self._browser.close()
        finally:
            if self._pw is not None:
                await self._pw.stop()
            self._pw = self._browser = self._context = None
            self._tabs.clear()
            self._active_id = None

    # ----------------------------------------------------------------- navigation
    async def goto(self, url: str) -> PageInfo:
        page = self._page()
        await page.goto(url, wait_until=_NAV_WAIT)
        # Script-rendered pages (SPAs, data fetched after load) are often still empty at
        # DOMContentLoaded; give the DOM a moment to stop changing before the agent looks.
        await self._settle_dom(page, max_ms=4000)
        return await self.page_info()

    async def back(self) -> PageInfo:
        return await self._go_history(back=True)

    async def forward(self) -> PageInfo:
        return await self._go_history(back=False)

    async def _go_history(self, *, back: bool) -> PageInfo:
        """Go back/forward robustly across engines.

        Uses wait_until="commit" so a back-forward-cache restore never hangs us, then waits for
        the location to actually change — some engines (notably Camoufox's Firefox) resolve
        go_back before the URL updates. The wait returns immediately once the URL has changed.
        """
        self._require(
            self.capabilities().history_nav,
            "history_nav",
            "this backend cannot navigate session history; re-issue goto() with the URL",
        )
        page = self._page()
        before = page.url
        navigate = page.go_back if back else page.go_forward
        with contextlib.suppress(Exception):
            await navigate(wait_until="commit")
        with contextlib.suppress(Exception):
            await page.wait_for_function("(u) => location.href !== u", arg=before, timeout=3000)
        await self._settle(page)
        return await self.page_info()

    async def reload(self) -> PageInfo:
        # commit + best-effort settle (not domcontentloaded): some engines, notably Camoufox's
        # Firefox, don't reliably re-fire DOMContentLoaded on reload and would otherwise hang.
        page = self._page()
        with contextlib.suppress(Exception):
            await page.reload(wait_until="commit")
        await self._settle(page)
        return await self.page_info()

    # ----------------------------------------------------------------- observation
    async def snapshot(self) -> Snapshot:
        page = self._page()
        raw_nodes = await page.evaluate(SNAPSHOT_JS)
        info = await self.page_info()
        return build_snapshot(info.url, info.title, raw_nodes, self._snapshot_max_chars)

    async def read_text(self) -> str:
        return await self._page().evaluate("() => document.body ? document.body.innerText : ''")

    async def page_info(self) -> PageInfo:
        page = self._page()
        title = await page.title()
        ready = await page.evaluate("() => document.readyState")
        return PageInfo(url=page.url, title=title, ready_state=str(ready))

    # ----------------------------------------------------------------- interaction
    async def click(self, ref: str) -> None:
        await (await self._resolve(ref)).click()
        await self._settle_dom(self._page())

    async def type(self, ref: str, text: str) -> None:
        locator = await self._resolve(ref)
        await _click_to_focus(locator)
        await locator.press_sequentially(text)
        await self._settle_dom(self._page())

    async def fill(self, ref: str, text: str) -> None:
        locator = await self._resolve(ref)
        await _click_to_focus(locator)
        await locator.fill(text)
        await self._settle_dom(self._page())

    async def press(self, keys: str) -> None:
        await self._page().keyboard.press(keys)
        await self._settle_dom(self._page())

    async def select(self, ref: str, value: str) -> None:
        await (await self._resolve(ref)).select_option(value)
        await self._settle_dom(self._page())

    async def upload(self, ref: str, paths: list[str]) -> None:
        await (await self._resolve(ref)).set_input_files(paths)
        await self._settle_dom(self._page())

    async def hover(self, ref: str) -> None:
        await (await self._resolve(ref)).hover()
        await self._settle_dom(self._page())

    async def scroll(
        self,
        ref: str | None = None,
        direction: str = "down",
        amount: float = 1.0,
        sticky: bool = False,
    ) -> dict[str, Any]:
        page = self._page()
        arg = {
            "id": normalize_ref(ref) if ref else None,
            "direction": direction,
            "amount": amount,
            "sticky": sticky,
        }
        count = "() => document.getElementsByTagName('*').length"
        before = await page.evaluate(count)
        result = await page.evaluate(SCROLL_JS, arg)
        if result.get("error") == "stale_ref":
            raise ValueError(_stale_ref_message(ref))
        await self._settle_dom(page)  # lazy loaders append content on scroll
        # Tell the agent whether scrolling loaded anything (infinite scroll, lazy lists).
        result["new_elements"] = max(0, await page.evaluate(count) - before)
        return result

    # ------------------------------------------------------- escape hatches / optional
    async def eval_js(self, script: str) -> Any:
        self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
        return await self._page().evaluate(script)

    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        page = self._page()
        if annotated:
            self._require(
                self.capabilities().annotated_screenshots,
                "annotated_screenshots",
                "use a chromium engine for annotated screenshots",
            )
            await page.evaluate(SNAPSHOT_JS)  # ensure refs are tagged
            await page.evaluate(_ANNOTATE_JS)
            try:
                return await page.screenshot()
            finally:
                await page.evaluate(_DEANNOTATE_JS)
        if ref is not None:
            return await (await self._resolve(ref)).screenshot()
        return await page.screenshot()

    # ----------------------------------------------------------------------- tabs
    async def tabs(self) -> list[TabInfo]:
        self._reconcile_tabs()
        result: list[TabInfo] = []
        for tab_id, page in list(self._tabs.items()):  # popups may register mid-loop
            try:
                title = await page.title()
            except Exception:  # noqa: BLE001 - a closing page should not break listing
                title = ""
            result.append(
                TabInfo(
                    tab_id=tab_id, url=page.url, title=title, active=(tab_id == self._active_id)
                )
            )
        return result

    async def new_tab(self, url: str | None = None) -> TabInfo:
        context = self._require_context()
        page = await context.new_page()
        tab_id = self._register_tab(page)
        if url:
            await page.goto(url, wait_until=_NAV_WAIT)
        return TabInfo(tab_id=tab_id, url=page.url, title=await page.title(), active=True)

    async def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        self._active_id = tab_id
        await self._tabs[tab_id].bring_to_front()

    async def close_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        page = self._tabs.pop(tab_id)
        await page.close()
        if self._active_id == tab_id:
            self._active_id = next(iter(self._tabs), None)

    # ------------------------------------------------------------------ introspection
    def capabilities(self) -> Capabilities:
        if self._profile is None:
            # Capability shape is known from the engine even before start(); default chromium.
            return capabilities_for_profile(
                Profile(
                    name="<unstarted>", backend=BackendType.PLAYWRIGHT_LAUNCH, engine="chromium"
                )
            )
        return capabilities_for_profile(self._profile)

    # --------------------------------------------------------------------- helpers
    def _register_tab(self, page: Page, *, activate: bool = True) -> str:
        self._tab_counter += 1
        tab_id = f"t{self._tab_counter}"
        self._tabs[tab_id] = page
        if activate:
            self._active_id = tab_id
        page.on("dialog", self._on_dialog)
        return tab_id

    async def _on_dialog(self, dialog) -> None:  # noqa: ANN001 - a Playwright Dialog
        """Answer alert/confirm/prompt/beforeunload by the dialog policy, and log it.

        Without a handler Playwright silently dismisses every dialog and the agent never knows.
        Alerts and leave-page prompts are accepted (dismissing them only blocks the page);
        confirms and prompts follow the policy, which defaults to dismiss.
        """
        action, prompt_text = self._dialog_policy
        if dialog.type in ("alert", "beforeunload"):
            action = "accept"
        with contextlib.suppress(Exception):
            if action == "accept":
                if dialog.type == "prompt" and prompt_text is not None:
                    await dialog.accept(prompt_text)
                else:
                    await dialog.accept()
            else:
                await dialog.dismiss()
        self._log_dialog(
            dialog.type, dialog.message, "accepted" if action == "accept" else "dismissed"
        )

    def _reconcile_tabs(self) -> None:
        """Adopt pages opened by the site (e.g. target=_blank) and drop closed ones.

        Crucially, adopting a site-opened popup must NOT change the active tab — a read-only
        ``tabs()`` call would otherwise silently redirect every subsequent op/ref to the popup.
        """
        context = self._context
        if context is None:
            return
        known = set(self._tabs.values())
        for page in context.pages:
            if page not in known:
                self._register_tab(page, activate=False)
        for tab_id, page in list(self._tabs.items()):
            if page.is_closed():
                del self._tabs[tab_id]
        if self._active_id not in self._tabs:
            self._active_id = next(iter(self._tabs), None)

    def _require_context(self) -> BrowserContext:
        if self._context is None:
            raise RuntimeError("backend not started; call start(profile) first")
        return self._context

    def _page(self) -> Page:
        if self._active_id is None or self._active_id not in self._tabs:
            raise RuntimeError("no active page; call start(profile) first")
        return self._tabs[self._active_id]

    async def _settle(self, page: Page) -> None:
        """Ensure the DOM is ready after a back/forward nav, tolerating bfcache restores.

        back/forward use wait_until="commit" so they never hang when Chromium restores a page
        from the back-forward cache (which does not re-fire DOMContentLoaded). This resolves
        immediately for a restored page and waits for a fresh parse otherwise.
        """
        # Best-effort: the navigation already committed, so never let this hang the agent.
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=5000)

    async def _settle_dom(self, page: Page, max_ms: int = 2500) -> None:
        """Wait (bounded) until the DOM stops changing; never fail or hang the action over it.

        The outer timeout covers what the in-page cap can't: a page that replaced setTimeout,
        or an alert()/confirm() the action opened, which blocks evaluation until dismissed.
        """
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                page.evaluate(SETTLE_JS, {"quiet_ms": 300, "max_ms": max_ms}),
                timeout=max_ms / 1000 + 2,
            )

    def _locator(self, ref: str):
        return self._page().locator(ref_selector(ref))

    async def _resolve(self, ref: str):
        """Resolve a ref to a present element, failing fast with a clear message if it is stale.

        Refs are assigned by ``snapshot()`` and tagged onto elements; they go stale after a
        navigation or DOM change. Rather than let a missing ref hang on Playwright's default
        timeout, we check presence up front and tell the agent to take a fresh snapshot.
        Playwright's CSS engine already pierces open shadow roots; elements inside frames are
        found by checking each frame (the main frame first).
        """
        selector = ref_selector(ref)
        page = self._page()
        main_origin = _origin(page.url)
        for frame in page.frames:
            # Only frames the snapshot can read (same origin, or about:/srcdoc). A cross-origin
            # frame (an ad, say) could carry planted data-bh-ref attributes that would catch a
            # ref which is merely stale in the real document.
            origin = _origin(frame.url)
            if origin and origin != main_origin:
                continue
            locator = frame.locator(selector).first
            with contextlib.suppress(Exception):
                if await locator.count():
                    return locator
        raise ValueError(_stale_ref_message(ref))
