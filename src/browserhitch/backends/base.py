"""The Backend ABC — the spine of browserhitch.

Every backend implements exactly this interface. The agent-facing surface (CLI + MCP)
talks to a ``Backend`` and never knows which concrete one it holds. Two rules keep the
abstraction honest:

1. Interaction is **ref-based**. The agent passes refs from the last ``snapshot()`` —
   never raw CSS/XPath. Backends translate refs to their own element handles internally.
2. A backend must **refuse** operations it cannot truthfully perform by raising
   :class:`~browserhitch.capabilities.UnsupportedCapability`, rather than degrading.
"""

from __future__ import annotations

import contextlib
import json
from abc import ABC, abstractmethod
from typing import Any

from browserhitch.capabilities import Capabilities, UnsupportedCapability
from browserhitch.models import PageInfo, Profile, Snapshot, TabInfo


class Backend(ABC):
    """Uniform browser-automation contract. All async except ``capabilities()``."""

    #: Short backend identifier used in structured errors (e.g. "playwright_launch").
    name: str = "backend"

    # ------------------------------------------------------------------ lifecycle
    @abstractmethod
    async def start(self, profile: Profile) -> None:
        """Bring the backend up for ``profile`` (launch/attach/connect)."""

    @abstractmethod
    async def stop(self) -> None:
        """Tear the backend down and release all resources. Idempotent."""

    # ----------------------------------------------------------------- navigation
    @abstractmethod
    async def goto(self, url: str) -> PageInfo: ...

    @abstractmethod
    async def back(self) -> PageInfo: ...

    @abstractmethod
    async def forward(self) -> PageInfo: ...

    @abstractmethod
    async def reload(self) -> PageInfo: ...

    # ------------------------------------------------------- observation (core contract)
    @abstractmethod
    async def snapshot(self) -> Snapshot:
        """An accessibility-tree snapshot with stable, agent-facing refs."""

    @abstractmethod
    async def read_text(self) -> str:
        """The visible text content of the current page."""

    @abstractmethod
    async def page_info(self) -> PageInfo:
        """url, title, ready state of the current page."""

    # ---------------------------------------------------------------- interaction
    @abstractmethod
    async def click(self, ref: str) -> None: ...

    @abstractmethod
    async def type(self, ref: str, text: str) -> None: ...

    @abstractmethod
    async def fill(self, ref: str, text: str) -> None: ...

    @abstractmethod
    async def press(self, keys: str) -> None: ...

    @abstractmethod
    async def select(self, ref: str, value: str) -> None: ...

    async def hover(self, ref: str) -> None:
        """Move the pointer over an element (reveals hover-only menus and captions)."""
        raise UnsupportedCapability("hover", self.name, "this backend cannot hover; try click")

    async def scroll(
        self,
        ref: str | None = None,
        direction: str = "down",
        amount: float = 1.0,
        sticky: bool = False,
    ) -> dict[str, Any]:
        """Scroll the page, or the scrollable container around ``ref``, by ``amount`` screens.

        Returns ``{"target": "page"|"element", "scrolled_px": int, "at_end": bool,
        "new_elements": int}`` (elements added while scrolling, e.g. by a lazy loader).
        """
        raise UnsupportedCapability(
            "scroll", self.name, "this backend cannot scroll; try press('PageDown')"
        )

    async def upload(self, ref: str, paths: list[str]) -> None:
        """Set the files of an <input type=file> (paths already vetted by the caller)."""
        raise UnsupportedCapability("upload", self.name, "this backend cannot upload files")

    # ------------------------------------------------------------------- dialogs
    # alert/confirm/prompt dialogs block the page. Backends that can see them answer them by the
    # current policy and log them here; the agent reads the log after each action. Confirms and
    # prompts are dismissed unless the agent opts in: accepting "Delete everything?" should be a
    # deliberate choice.
    _dialog_policy: tuple[str, str | None] = ("dismiss", None)

    def set_dialog_policy(self, action: str, prompt_text: str | None = None) -> None:
        if action not in ("accept", "dismiss"):
            raise ValueError("action must be 'accept' or 'dismiss'")
        self._dialog_policy = (action, prompt_text)

    def _log_dialog(self, kind: str, message: str, handled: str) -> None:
        log = self.__dict__.setdefault("_dialog_log", [])
        log.append({"type": kind, "message": message[:500], "handled": handled})
        del log[:-20]

    def pop_dialogs(self) -> list[dict[str, str]]:
        """Dialogs seen since the last call (oldest first)."""
        log = self.__dict__.get("_dialog_log", [])
        out, log[:] = list(log), []
        return out

    # ----------------------------------------------------------------- hand-off
    async def handoff(self, message: str, timeout_s: float = 300.0) -> dict[str, Any]:
        """Show the user a banner in the visible browser and wait until they click Done.

        For steps only a person should do: logging in, 2FA, a captcha. Refused for headless
        sessions (nobody can see the banner). Re-injects the banner if the page navigates.
        """
        import asyncio
        import time

        profile = getattr(self, "_profile", None)
        if profile is not None and profile.headless and self.name != "chromium_attach":
            raise UnsupportedCapability(
                "headed", self.name, "use a visible (headless = false) or attached profile"
            )
        start = time.monotonic()
        while time.monotonic() - start < timeout_s:
            try:
                state = await self.eval_js(_HANDOFF_JS.replace("__MSG__", _js_string(message)))
            except Exception:  # noqa: BLE001 - page navigating; try again shortly
                state = None
            if state == "done":
                with contextlib.suppress(Exception):
                    await self.eval_js(_HANDOFF_REMOVE_JS)
                info = await self.page_info()
                return {
                    "done": True,
                    "waited_s": round(time.monotonic() - start, 1),
                    "url": info.url,
                    "title": info.title,
                }
            await asyncio.sleep(1.0)
        with contextlib.suppress(Exception):
            await self.eval_js(_HANDOFF_REMOVE_JS)
        return {"done": False, "waited_s": round(time.monotonic() - start, 1)}

    # ----------------------------------------------------- escape hatches / optional
    @abstractmethod
    async def eval_js(self, script: str) -> Any:
        """Evaluate JS in page context. May raise UnsupportedCapability (e.g. stealth)."""

    @abstractmethod
    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        """PNG bytes of the page or a single element.

        ``annotated=True`` overlays the snapshot refs on the image and requires the
        ``annotated_screenshots`` capability; backends without it must raise
        :class:`~browserhitch.capabilities.UnsupportedCapability`.
        """

    # ----------------------------------------------------------------------- tabs
    @abstractmethod
    async def tabs(self) -> list[TabInfo]: ...

    @abstractmethod
    async def new_tab(self, url: str | None = None) -> TabInfo: ...

    @abstractmethod
    async def switch_tab(self, tab_id: str) -> None: ...

    @abstractmethod
    async def close_tab(self, tab_id: str) -> None: ...

    # ------------------------------------------------------------------ introspection
    @abstractmethod
    def capabilities(self) -> Capabilities:
        """Truthful report of what this backend can do. Never lie here."""

    # --------------------------------------------------------------------- helpers
    def _require(self, supported: bool, capability: str, hint: str) -> None:
        """Raise the structured error if ``supported`` is False. Shared guard for backends."""
        if not supported:
            raise UnsupportedCapability(capability=capability, backend=self.name, hint=hint)

    async def __aenter__(self) -> Backend:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()


def _js_string(text: str) -> str:
    return json.dumps(text)


# Shows (or keeps showing) the hand-off banner; returns "done" once the user clicked Done.
_HANDOFF_JS = r"""
() => {
  if (window.__bhHandoffDone) return 'done';
  if (!document.getElementById('__bh_handoff')) {
    const bar = document.createElement('div');
    bar.id = '__bh_handoff';
    bar.setAttribute('role', 'alert');
    bar.style.cssText = 'position:fixed;left:0;right:0;top:0;z-index:2147483647;display:flex;'
      + 'gap:12px;align-items:center;padding:10px 16px;background:#1f2937;color:#fff;'
      // lastgate-ignore-next-line: CSS, not a secret
      + 'font:15px/1.4 system-ui,sans-serif;box-shadow:0 2px 8px rgba(0,0,0,.3)';
    const msg = document.createElement('span');
    msg.style.flex = '1';
    msg.textContent = 'Your AI agent is waiting for you: ' + __MSG__;
    const btn = document.createElement('button');
    btn.textContent = 'Done, continue';
    btn.style.cssText = 'padding:6px 14px;border:0;border-radius:6px;background:#22c55e;'
      + 'color:#000;font-weight:600;cursor:pointer';
    btn.addEventListener('click', () => { window.__bhHandoffDone = true; bar.remove(); });
    bar.append(msg, btn);
    (document.body || document.documentElement).appendChild(bar);
  }
  return 'waiting';
}
"""
_HANDOFF_REMOVE_JS = (
    "() => { const b = document.getElementById('__bh_handoff'); if (b) b.remove();"
    " delete window.__bhHandoffDone; return true; }"
)
