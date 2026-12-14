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
        self, ref: str | None = None, direction: str = "down", amount: float = 1.0
    ) -> dict[str, Any]:
        """Scroll the page, or the scrollable container around ``ref``, by ``amount`` screens.

        Returns ``{"target": "page"|"element", "scrolled_px": int, "at_end": bool,
        "new_elements": int}`` (elements added while scrolling, e.g. by a lazy loader).
        """
        raise UnsupportedCapability(
            "scroll", self.name, "this backend cannot scroll; try press('PageDown')"
        )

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
