"""Core data models shared across the agent-facing surface and every backend.

These are the *contract* types. The agent never sees backend-specific objects — only
``Profile``, ``PageInfo``, ``Snapshot``/``SnapshotNode``, and ``TabInfo``. Keep them
backend-agnostic; if a field only makes sense for one backend, it does not belong here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class BackendType(StrEnum):
    """The backend kinds browserhitch knows how to construct."""

    PLAYWRIGHT_LAUNCH = "playwright_launch"
    CHROMIUM_ATTACH = "chromium_attach"
    STEALTH = "stealth"
    SAFARI = "safari"
    SAFARI_ATTACH = "safari_attach"
    EXTENSION_ATTACH = "extension_attach"


# Engines that ``playwright_launch`` can drive directly.
LAUNCH_ENGINES = frozenset({"chromium", "firefox", "webkit"})
# Stealth sub-backends, all behind the same StealthBackend interface.
STEALTH_ENGINES = frozenset(
    {"camoufox", "camoucat", "invisible_playwright", "nodriver", "patchright"}
)


@dataclass(frozen=True)
class Profile:
    """A named binding of (backend type + connection params + persistence + identity).

    This is the unit the Profile/Identity Manager resolves. ``extra`` carries any
    forward-compatible keys a backend may read without widening this dataclass.
    """

    name: str
    backend: BackendType
    engine: str | None = None
    persistent: bool = False
    user_data_dir: str | None = None
    cdp_url: str | None = None
    launch_hint: str | None = None
    # True | False | "virtual" (Camoufox virtual-display mode).
    headless: bool | str = True
    fingerprint_os: str | None = None
    fingerprint_seed: int | None = None
    # Optional config value, validated by the loader (rejected as True on any non-attach
    # backend). It does NOT drive capabilities() — real_session is determined by backend type —
    # so its only job is to let the loader catch a dishonest config at load time.
    real_session_override: bool | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PageInfo:
    """The minimal page identity the agent needs after any navigation."""

    url: str
    title: str
    ready_state: str  # "loading" | "interactive" | "complete"


@dataclass(frozen=True)
class SnapshotNode:
    """A single addressable element in an accessibility-tree snapshot.

    ``ref`` is the stable, agent-facing handle (e.g. ``@e1``). The same ref must resolve
    to the same element across consecutive snapshots of an unchanged page — that stability
    is the whole point of the snapshot contract.
    """

    ref: str
    role: str
    name: str
    value: str | None = None
    depth: int = 0
    # Whether the element intersects the viewport when snapshotted (drives truncation priority).
    in_view: bool = True
    # Optional flags the agent may use to decide what is interactable.
    disabled: bool = False
    checked: bool | None = None


@dataclass(frozen=True)
class Snapshot:
    """A ref-keyed accessibility snapshot plus a token-lean text rendering.

    ``nodes`` is in document order. ``text`` is the rendered tree the agent reads; it is
    the same information as ``nodes`` but compact. ``truncated`` flags that ``text`` was
    clipped to the configured ``snapshot_max_chars`` budget.
    """

    url: str
    title: str
    nodes: tuple[SnapshotNode, ...]
    text: str
    truncated: bool = False

    def ref_set(self) -> frozenset[str]:
        return frozenset(n.ref for n in self.nodes)


@dataclass(frozen=True)
class TabInfo:
    """One open tab/page within a backend session."""

    tab_id: str
    url: str
    title: str
    active: bool = False
