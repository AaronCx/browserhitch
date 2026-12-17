"""``NodriverBackend`` — the ``nodriver`` stealth engine (a fresh identity, NOT your session).

nodriver drives a real Chrome over its own minimal CDP client: no WebDriver, no Playwright, and no
``Runtime.enable`` (the main CDP tell anti-bot scripts probe for). Because it is not Playwright,
it cannot reuse :class:`PlaywrightLaunchBackend`; it implements the contract directly:

  * snapshots/refs reuse the shared ``SNAPSHOT_JS`` + ``data-bh-ref`` tagging, evaluated with
    ``Runtime.evaluate`` in the page's main world;
  * clicks and keystrokes go through ``Input.dispatch*`` events, so the page sees trusted input.

Selected by a profile with ``backend = "stealth"`` and ``engine = "nodriver"``. It needs the
optional ``nodriver`` extra and a locally installed Chrome/Chromium.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from browserhitch.backends.base import Backend
from browserhitch.backends.playwright_launch import _ANNOTATE_JS, _DEANNOTATE_JS
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.dom_js import (
    DEEP_FIND_JS,
    DIALOG_DRAIN_JS,
    DIALOG_SHIM_JS,
    POINT_JS,
    SCROLL_JS,
    SETTLE_JS,
    call,
)
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.snapshot import SNAPSHOT_JS, build_snapshot, normalize_ref, ref_selector

_NAV_TIMEOUT = 15.0

# Playwright-style key names -> (key, code, windowsVirtualKeyCode, text).
_KEYS: dict[str, tuple[str, str, int, str]] = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Escape": ("Escape", "Escape", 27, ""),
    "Tab": ("Tab", "Tab", 9, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
}
# CDP modifier bit flags.
_MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}

# Select an <option> by value, falling back to its label (Playwright select_option semantics).
_SELECT_JS = r"""
(el, value) => {
  const opts = Array.from(el.options || []);
  const opt = opts.find((o) => o.value === value) || opts.find((o) => o.label === value);
  if (!opt) throw new Error('no option with value or label ' + JSON.stringify(value));
  el.value = opt.value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
}
"""


def _find_windows_chrome() -> str | None:
    """Locate Chrome on Windows even when the Program Files env vars are absent.

    nodriver searches only %PROGRAMFILES%-style variables, which an MCP client's restricted
    server environment may not pass, so also try the standard folders under %SYSTEMDRIVE%.
    Elsewhere (or if nothing is found) nodriver's own discovery applies.
    """
    if sys.platform != "win32":
        return None
    drive = os.environ.get("SYSTEMDRIVE", "C:")
    roots = [
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("PROGRAMW6432"),
        f"{drive}/Program Files",
        f"{drive}/Program Files (x86)",
        os.environ.get("LOCALAPPDATA"),
    ]
    for root in filter(None, roots):
        for rel in ("Google/Chrome/Application/chrome.exe", "Chromium/Application/chrome.exe"):
            candidate = Path(root) / rel
            if candidate.is_file():
                return str(candidate)
    return None


def _stale(ref: str | None) -> str:
    return (
        f"ref {ref!r} is not on the current page; call snapshot() first "
        f"(refs are assigned by snapshot and become stale after navigation)"
    )


class NodriverBackend(Backend):
    """Fresh stealth session over nodriver-driven Chrome."""

    name = "stealth"

    def __init__(self, snapshot_max_chars: int = 8000) -> None:
        self._snapshot_max_chars = snapshot_max_chars
        self._profile: Profile | None = None
        self._uc: Any = None  # the nodriver module, imported on start()
        self._browser: Any = None
        self._tabs: dict[str, Any] = {}
        self._active_id: str | None = None
        self._tab_counter = 0

    # ------------------------------------------------------------------ lifecycle
    async def start(self, profile: Profile) -> None:
        try:
            import nodriver
        except ImportError as exc:
            raise RuntimeError(
                "nodriver is not installed; install the nodriver extra "
                "(uv sync --inexact --extra nodriver) and make sure Chrome is installed, "
                "or use another stealth engine"
            ) from exc
        self._uc = nodriver
        self._profile = profile
        headless = True if profile.headless == "virtual" else bool(profile.headless)
        kwargs: dict[str, Any] = {"headless": headless}
        executable = profile.extra.get("browser_executable_path") or _find_windows_chrome()
        if executable:
            kwargs["browser_executable_path"] = executable
        self._browser = await nodriver.start(**kwargs)
        tab = await self._browser.get("about:blank")
        self._register_tab(tab)
        await self._watch_dialogs(tab)

    async def stop(self) -> None:
        try:
            if self._browser is not None:
                # nodriver's stop() terminates the Chrome process and schedules the websocket
                # close on this loop; yield so that close runs before we return.
                self._browser.stop()
                await asyncio.sleep(0.5)
        finally:
            self._browser = None
            self._tabs.clear()
            self._active_id = None

    # ----------------------------------------------------------------- navigation
    async def goto(self, url: str) -> PageInfo:
        tab = self._page()
        await tab.get(url)
        await self._wait_ready(tab)
        await self._settle(tab, max_ms=4000)  # script-rendered content arrives after parse
        return await self.page_info()

    async def back(self) -> PageInfo:
        return await self._go_history("history.back()")

    async def forward(self) -> PageInfo:
        return await self._go_history("history.forward()")

    async def _go_history(self, expression: str) -> PageInfo:
        tab = self._page()
        before = await self._eval(tab, "location.href")
        await self._eval(tab, expression)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if await self._eval(tab, "location.href") != before:
                break
            await asyncio.sleep(0.05)
        await self._wait_ready(tab)
        return await self.page_info()

    async def reload(self) -> PageInfo:
        tab = self._page()
        await tab.send(self._uc.cdp.page.reload())
        await asyncio.sleep(0.2)
        await self._wait_ready(tab)
        return await self.page_info()

    # ----------------------------------------------------------------- observation
    async def snapshot(self) -> Snapshot:
        tab = self._page()
        raw_nodes = await self._eval(tab, f"({SNAPSHOT_JS})()")
        info = await self.page_info()
        return build_snapshot(info.url, info.title, raw_nodes, self._snapshot_max_chars)

    async def read_text(self) -> str:
        return await self._eval(self._page(), "document.body ? document.body.innerText : ''")

    async def page_info(self) -> PageInfo:
        url, title, ready = await self._eval(
            self._page(), "[location.href, document.title, document.readyState]"
        )
        return PageInfo(url=url, title=title, ready_state=str(ready))

    # ----------------------------------------------------------------- interaction
    # Elements in the top document use nodriver's element API. Elements inside open shadow roots
    # or same-origin frames (which DOM.querySelector can't reach) are located by script and
    # driven with trusted Input events at their on-screen position.
    async def click(self, ref: str) -> None:
        await self._sync_dialog_policy()
        element = await self._element(ref)
        if element is not None:
            await element.scroll_into_view()
            await element.mouse_click()
        else:
            await self._mouse_click(*await self._point(ref))
        await self._settle(self._page())

    async def type(self, ref: str, text: str) -> None:
        await self._sync_dialog_policy()
        element = await self._element(ref)
        if element is not None:
            await self._click_to_focus(element)
            await element.send_keys(text)
        else:
            with contextlib.suppress(Exception):
                await self._mouse_click(*await self._point(ref))
            await self._deep_focus(ref, clear=False)
            await self._page().send(self._uc.cdp.input_.insert_text(text))
        await self._settle(self._page())

    async def fill(self, ref: str, text: str) -> None:
        await self._sync_dialog_policy()
        element = await self._element(ref)
        if element is not None:
            await self._click_to_focus(element)
            await element.clear_input()
            await element.send_keys(text)
        else:
            with contextlib.suppress(Exception):
                await self._mouse_click(*await self._point(ref))
            await self._deep_focus(ref, clear=True)
            await self._page().send(self._uc.cdp.input_.insert_text(text))
        await self._settle(self._page())

    async def upload(self, ref: str, paths: list[str]) -> None:
        element = await self._element(ref)
        if element is None:
            raise ValueError(
                f"ref {ref!r}: file inputs inside shadow DOM or frames can't be set on this "
                f"backend (or the ref is stale; call snapshot())"
            )
        await element.send_file(*paths)
        await self._settle(self._page())

    def _shim_call(self) -> str:
        """The dialog shim call for the current policy, under this session's hidden key."""
        key = self.__dict__.setdefault("_dialog_key", "bh-" + secrets.token_hex(8))
        policy = json.dumps(list(self._dialog_policy))
        # lastgate-ignore-next-line: builds page JavaScript, not a secret
        return f"({DIALOG_SHIM_JS.strip()})({json.dumps(key)}, {policy})"

    async def _watch_dialogs(self, tab: Any) -> None:
        """Make dialogs non-blocking on this tab: a shim replaces alert/confirm/prompt before
        page scripts run, on this and every later document, with the current policy built in
        (CDP-level dialog answering stalls the page under nodriver)."""
        page_cdp = self._uc.cdp.page
        registered = self.__dict__.setdefault("_shim_ids", {})
        old = registered.pop(id(tab), None)
        if old is not None:
            with contextlib.suppress(Exception):
                await tab.send(page_cdp.remove_script_to_evaluate_on_new_document(old))
        with contextlib.suppress(Exception):
            registered[id(tab)] = await tab.send(
                page_cdp.add_script_to_evaluate_on_new_document(source=self._shim_call())
            )
        with contextlib.suppress(Exception):
            await self._eval(tab, self._shim_call())
        self._shim_policy = self._dialog_policy

    async def _sync_dialog_policy(self) -> None:
        """Before an action that may open a dialog: apply the current policy to the page, and to
        the new-document shim if it changed (so it holds on pages the action loads)."""
        if getattr(self, "_shim_policy", None) != self._dialog_policy:
            for tab in list(self._tabs.values()):
                await self._watch_dialogs(tab)
        with contextlib.suppress(Exception):
            await self._eval(self._page(), self._shim_call())

    async def _collect_dialogs(self, tab: Any) -> None:
        key = self.__dict__.setdefault("_dialog_key", "bh-" + secrets.token_hex(8))
        with contextlib.suppress(Exception):
            drained = await self._eval(tab, f"({DIALOG_DRAIN_JS.strip()})({json.dumps(key)})")
            for d in drained or []:
                self._log_dialog(d["type"], d["message"], d["handled"])

    async def hover(self, ref: str) -> None:
        await self._sync_dialog_policy()
        x, y = await self._point(ref)
        await self._page().send(self._uc.cdp.input_.dispatch_mouse_event("mouseMoved", x, y))
        await self._settle(self._page())

    async def scroll(
        self,
        ref: str | None = None,
        direction: str = "down",
        amount: float = 1.0,
        sticky: bool = False,
    ) -> dict[str, Any]:
        arg = {
            "id": normalize_ref(ref) if ref else None,
            "direction": direction,
            "amount": amount,
            "sticky": sticky,
        }
        count = "document.getElementsByTagName('*').length"
        before = await self._eval(self._page(), count)
        result = await self._eval(self._page(), call(SCROLL_JS, json.dumps(arg)))
        if result.get("error") == "stale_ref":
            raise ValueError(_stale(ref))
        await self._settle(self._page())
        result["new_elements"] = max(0, await self._eval(self._page(), count) - before)
        return result

    async def press(self, keys: str) -> None:
        await self._sync_dialog_policy()
        *mods, key = keys.split("+")
        modifiers = sum(_MODIFIERS.get(m, 0) for m in mods)
        if key in _KEYS:
            key_name, code, vk, text = _KEYS[key]
        elif len(key) == 1:
            key_name, code, vk, text = key, f"Key{key.upper()}", ord(key.upper()), key
        else:
            raise ValueError(f"unsupported key {key!r}")
        if modifiers & ~_MODIFIERS["Shift"]:
            text = ""  # a chord like Control+A types no character
        input_ = self._uc.cdp.input_
        tab = self._page()
        await tab.send(
            input_.dispatch_key_event(
                "keyDown" if text else "rawKeyDown",
                modifiers=modifiers,
                key=key_name,
                code=code,
                windows_virtual_key_code=vk,
                text=text or None,
            )
        )
        await tab.send(
            input_.dispatch_key_event(
                "keyUp", modifiers=modifiers, key=key_name, code=code, windows_virtual_key_code=vk
            )
        )
        await self._settle(tab)

    async def select(self, ref: str, value: str) -> None:
        await self._sync_dialog_policy()
        found = self._deep_find_expr(ref)
        if not await self._eval(self._page(), f"!!{found}"):
            raise ValueError(_stale(ref))
        await self._eval(self._page(), f"({_SELECT_JS})({found}, {json.dumps(value)})")
        await self._settle(self._page())

    # ------------------------------------------------------- escape hatches / optional
    async def eval_js(self, script: str) -> Any:
        self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
        # Like Playwright's evaluate: call a function expression, else take the expression's
        # value; await promises; return JSON-safe data (a Window/Node can't be sent by value, so
        # it comes back as its string form). Runtime.evaluate runs in the page's main world.
        wrapped = (
            f"(async () => {{ let v = ({script}); if (typeof v === 'function') v = v();"
            " v = await v; if (v === null || typeof v !== 'object') return v;"
            " try { return JSON.parse(JSON.stringify(v)); } catch (e) { return String(v); } })()"
        )
        return await self._eval(self._page(), wrapped)

    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        tab = self._page()
        page_cdp = self._uc.cdp.page
        if annotated:
            self._require(
                self.capabilities().annotated_screenshots,
                "annotated_screenshots",
                "use a chromium engine for annotated screenshots",
            )
            await self._eval(tab, f"({SNAPSHOT_JS})()")  # ensure refs are tagged
            await self._eval(tab, f"({_ANNOTATE_JS})()")
            try:
                data = await tab.send(page_cdp.capture_screenshot(format_="png"))
            finally:
                await self._eval(tab, f"({_DEANNOTATE_JS})()")
            return base64.b64decode(data)
        clip = None
        if ref is not None:
            found = self._deep_find_expr(ref)
            if not await self._eval(tab, f"!!{found}"):
                raise ValueError(_stale(ref))
            x, y, w, h = await self._eval(
                tab,
                f"(() => {{ const el = {found}; el.scrollIntoView({{behavior: 'instant'}});"
                " const r = el.getBoundingClientRect();"
                " return [r.left + scrollX, r.top + scrollY, r.width, r.height]; })()",
            )
            clip = page_cdp.Viewport(x=x, y=y, width=max(w, 1), height=max(h, 1), scale=1)
        data = await tab.send(
            page_cdp.capture_screenshot(
                format_="png", clip=clip, capture_beyond_viewport=bool(clip)
            )
        )
        return base64.b64decode(data)

    # ----------------------------------------------------------------------- tabs
    async def tabs(self) -> list[TabInfo]:
        await self._reconcile_tabs()
        result: list[TabInfo] = []
        for tab_id, tab in self._tabs.items():
            try:
                url, title = await self._eval(tab, "[location.href, document.title]")
            except Exception:  # noqa: BLE001 - a closing tab should not break listing
                url, title = tab.target.url, ""
            result.append(
                TabInfo(tab_id=tab_id, url=url, title=title, active=(tab_id == self._active_id))
            )
        return result

    async def new_tab(self, url: str | None = None) -> TabInfo:
        browser = self._require_browser()
        tab = await browser.get(url or "about:blank", new_tab=True)
        tab_id = self._register_tab(tab)
        await self._watch_dialogs(tab)
        await self._wait_ready(tab)
        url_now, title = await self._eval(tab, "[location.href, document.title]")
        return TabInfo(tab_id=tab_id, url=url_now, title=title, active=True)

    async def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        self._active_id = tab_id
        await self._tabs[tab_id].activate()

    async def close_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        tab = self._tabs.pop(tab_id)
        await tab.close()
        if self._active_id == tab_id:
            self._active_id = next(iter(self._tabs), None)

    # ------------------------------------------------------------------ introspection
    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(
            name="<unstarted>", backend=BackendType.STEALTH, engine="nodriver"
        )
        return capabilities_for_profile(profile)

    # --------------------------------------------------------------------- helpers
    async def _eval(self, tab: Any, expression: str) -> Any:
        """Runtime.evaluate in the main world, returning the exact value (False/0/None too)."""
        runtime = self._uc.cdp.runtime
        remote, errors = await tab.send(
            runtime.evaluate(
                expression=expression,
                await_promise=True,
                return_by_value=True,
                user_gesture=True,
            )
        )
        if errors is not None:
            detail = errors.exception.description if errors.exception else errors.text
            raise RuntimeError(f"JS error: {detail}")
        return remote.value

    async def _wait_ready(self, tab: Any) -> None:
        """Wait until the DOM is parsed (domcontentloaded-equivalent), bounded."""
        deadline = time.monotonic() + _NAV_TIMEOUT
        while time.monotonic() < deadline:
            try:
                if await self._eval(tab, "document.readyState") != "loading":
                    return
            except Exception:  # noqa: BLE001 - context swapped mid-navigation; retry
                pass
            await asyncio.sleep(0.05)

    async def _element(self, ref: str) -> Any:
        """The ref's element if it is in the top document (nodriver Element), else None."""
        return await self._page().query_selector(ref_selector(ref))

    def _deep_find_expr(self, ref: str) -> str:
        """JS expression for the ref's element wherever the snapshot looks (shadow, frames)."""
        return call(DEEP_FIND_JS, json.dumps(normalize_ref(ref)))

    async def _point(self, ref: str) -> tuple[float, float]:
        """Top-level viewport point at the element's center (scrolled into view), or stale."""
        res = await self._eval(self._page(), call(POINT_JS, json.dumps({"id": normalize_ref(ref)})))
        if not isinstance(res, dict) or res.get("error"):
            raise ValueError(_stale(ref))
        return float(res["x"]), float(res["y"])

    async def _click_to_focus(self, element: Any) -> None:
        """Click a field before typing (some pages ignore input that wasn't preceded by a real
        click); fall back to plain focus if the click fails."""
        try:
            await element.scroll_into_view()
            await element.mouse_click()
        except Exception:  # noqa: BLE001
            await element.focus()

    async def _mouse_click(self, x: float, y: float) -> None:
        input_ = self._uc.cdp.input_
        left = input_.MouseButton.LEFT
        tab = self._page()
        await tab.send(input_.dispatch_mouse_event("mouseMoved", x, y))
        await tab.send(
            input_.dispatch_mouse_event("mousePressed", x, y, button=left, click_count=1)
        )
        await tab.send(
            input_.dispatch_mouse_event("mouseReleased", x, y, button=left, click_count=1)
        )

    async def _deep_focus(self, ref: str, *, clear: bool) -> None:
        found = self._deep_find_expr(ref)
        reset = (
            "if ('value' in el) { el.value = ''; }"
            " else if (el.isContentEditable) { el.textContent = ''; }"
            " el.dispatchEvent(new Event('input', {bubbles: true}));"
            if clear
            else ""
        )
        ok = await self._eval(
            self._page(),
            f"(() => {{ const el = {found}; if (!el) return false; el.focus(); {reset}"
            " return true; })()",
        )
        if not ok:
            raise ValueError(_stale(ref))

    async def _settle(self, tab: Any, max_ms: int = 2500) -> None:
        """Wait (bounded) until the DOM stops changing; never fail the action over it."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self._eval(tab, call(SETTLE_JS, json.dumps({"quiet_ms": 300, "max_ms": max_ms}))),
                timeout=max_ms / 1000 + 2,
            )
        await self._collect_dialogs(tab)

    def _register_tab(self, tab: Any, *, activate: bool = True) -> str:
        self._tab_counter += 1
        tab_id = f"t{self._tab_counter}"
        self._tabs[tab_id] = tab
        if activate:
            self._active_id = tab_id
        return tab_id

    async def _reconcile_tabs(self) -> None:
        """Adopt site-opened tabs (without activating them) and drop closed ones."""
        browser = self._browser
        if browser is None:
            return
        await browser.update_targets()
        live = list(browser.tabs)
        known = set(map(id, self._tabs.values()))
        for tab in live:
            if id(tab) not in known:
                self._register_tab(tab, activate=False)
                await self._watch_dialogs(tab)
        live_ids = set(map(id, live))
        for tab_id, tab in list(self._tabs.items()):
            if id(tab) not in live_ids:
                del self._tabs[tab_id]
        if self._active_id not in self._tabs:
            self._active_id = next(iter(self._tabs), None)

    def _require_browser(self) -> Any:
        if self._browser is None:
            raise RuntimeError("backend not started; call start(profile) first")
        return self._browser

    def _page(self) -> Any:
        if self._active_id is None or self._active_id not in self._tabs:
            raise RuntimeError("no active page; call start(profile) first")
        return self._tabs[self._active_id]
