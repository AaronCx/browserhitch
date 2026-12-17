"""Capability negotiation — so honesty is *enforced*, not merely documented.

Every backend reports a frozen ``Capabilities`` record. The agent-facing layer (CLI + MCP)
reads it and, when the agent requests something a backend cannot truthfully do, raises
``UnsupportedCapability`` which serializes to a structured error. The cardinal rule:
**never silently degrade.** An agent that asks for the real, logged-in session and is handed
a fresh one will make bad decisions, so we refuse loudly instead.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from browserhitch.models import BackendType, Profile


@dataclass(frozen=True)
class Capabilities:
    """What a backend can *truthfully* do. Construct it to match physics, not config."""

    real_session: bool  # True only for ChromiumAttach (the user's real cookies)
    stealth: bool  # True only for the Stealth backend
    headless: bool  # False for Safari (a visible window is required)
    annotated_screenshots: bool  # CDP path only
    js_eval: bool  # may be False/limited in stealth mode
    cross_engine: str  # "chromium" | "firefox" | "webkit" | "camoufox" | "camoucat" | "safari"
    concurrent_sessions: int  # 1 for Safari, N otherwise
    # back/forward session-history navigation. False for Camoufox, whose patched Firefox does
    # not expose it — so back()/forward() refuse loudly instead of silently staying put.
    history_nav: bool = True

    def check_consistency(self) -> None:
        """Assert internal invariants. Raises ``ValueError`` on a dishonest record.

        These mirror the hard constraints in the build spec: only Chromium-family attach
        can be a real session; Safari is never headless and is single-session; stealth and
        real_session are mutually exclusive (a fresh fingerprinted identity is not *you*).
        """
        if self.real_session and self.stealth:
            raise ValueError("real_session and stealth are mutually exclusive")
        if self.cross_engine == "safari":
            if self.headless:
                raise ValueError("Safari cannot run headless")
            if self.concurrent_sessions != 1:
                raise ValueError("Safari supports a single concurrent session")
        # A real session is the user's own running browser: Chromium attached over CDP, Safari
        # driven through Apple Events, or Firefox/Zen through the bridge extension.
        if self.real_session and self.cross_engine not in {"chromium", "safari", "firefox"}:
            raise ValueError("real_session is only honest for the attach backends")
        if self.real_session and not self.js_eval:
            raise ValueError("an attach backend needs page script access")
        if self.concurrent_sessions < 1:
            raise ValueError("concurrent_sessions must be >= 1")


class UnsupportedCapability(Exception):
    """Raised when the agent requests an operation a backend cannot honestly perform.

    Serializes (via :meth:`to_error`) to the structured shape the MCP layer returns rather
    than degrading to a different behaviour.
    """

    def __init__(self, capability: str, backend: str, hint: str) -> None:
        self.capability = capability
        self.backend = backend
        self.hint = hint
        super().__init__(f"unsupported_capability: {capability} on backend {backend!r} — {hint}")

    def to_error(self) -> dict[str, str]:
        return {
            "error": "unsupported_capability",
            "capability": self.capability,
            "backend": self.backend,
            "hint": self.hint,
        }


def capabilities_as_dict(caps: Capabilities) -> dict[str, object]:
    """Plain-dict view for CLI/MCP serialization."""
    return asdict(caps)


# Default concurrency for the multi-session backends (Safari overrides to 1).
_DEFAULT_CONCURRENCY = 8
_STEALTH_CONCURRENCY = 4

# What each stealth engine really is: invisible_playwright is Playwright Firefox, Patchright is a
# patched Chromium driver, and Camoufox/Camoucat are their own patched Firefox/Juggler builds.
_STEALTH_CROSS_ENGINE = {
    "camoufox": "camoufox",
    "camoucat": "camoucat",
    "invisible_playwright": "firefox",
    "nodriver": "chromium",
    "patchright": "chromium",
}
# Patched-Firefox builds that do not expose session-history navigation, so back()/forward()
# refuse loudly instead of silently staying put. (Camoucat does navigate history; the contract
# suite's test_navigation_history exercises it.)
_NO_HISTORY_NAV_ENGINES = frozenset({"camoufox"})

#: Actionable hint shown when a required capability is missing, keyed by capability name.
CAPABILITY_HINTS: dict[str, str] = {
    "real_session": (
        "use an attach profile for logged-in sessions: chromium_attach (Chrome/Edge/Brave), "
        "safari_attach, or extension_attach (Firefox/Zen)"
    ),
    "stealth": (
        "use a stealth profile (engine=camoufox, camoucat, nodriver, patchright or "
        "invisible_playwright)"
    ),
    "annotated_screenshots": "use a chromium engine (CDP) for annotated screenshots",
    "js_eval": "this backend does not expose JS evaluation",
    "headless": "this backend requires a visible window (no headless mode)",
    "history_nav": "this backend cannot navigate session history; re-issue goto() with the URL",
}


def capabilities_for_profile(profile: Profile) -> Capabilities:
    """Compute a backend's capabilities from its profile *without launching a browser*.

    Each backend's ``capabilities()`` delegates here, so the static preview shown by
    ``browserhitch profiles show`` and the live report from a running session agree exactly.
    The values encode physics (build spec §2), not configuration wishes.
    """
    backend = profile.backend
    if backend is BackendType.PLAYWRIGHT_LAUNCH:
        engine = profile.engine or "chromium"
        caps = Capabilities(
            real_session=False,
            stealth=False,
            headless=True,
            annotated_screenshots=(engine == "chromium"),
            js_eval=True,
            cross_engine=engine,
            concurrent_sessions=_DEFAULT_CONCURRENCY,
        )
    elif backend is BackendType.CHROMIUM_ATTACH:
        caps = Capabilities(
            real_session=True,
            stealth=False,
            headless=True,
            annotated_screenshots=True,
            js_eval=True,
            cross_engine="chromium",
            concurrent_sessions=_DEFAULT_CONCURRENCY,
        )
    elif backend is BackendType.STEALTH:
        engine = profile.engine or "camoufox"
        cross = _STEALTH_CROSS_ENGINE.get(engine, engine)
        caps = Capabilities(
            real_session=False,
            stealth=True,
            headless=True,
            # Annotated screenshots are a Chromium-only path; Patchright is Chromium.
            annotated_screenshots=(cross == "chromium"),
            js_eval=True,
            cross_engine=cross,
            concurrent_sessions=_STEALTH_CONCURRENCY,
            history_nav=engine not in _NO_HISTORY_NAV_ENGINES,
        )
    elif backend is BackendType.SAFARI:
        caps = Capabilities(
            real_session=False,
            stealth=False,
            headless=False,
            annotated_screenshots=False,
            js_eval=True,
            cross_engine="safari",
            concurrent_sessions=1,
        )
    elif backend is BackendType.SAFARI_ATTACH:
        # The user's own Safari, driven through Apple Events: real cookies and logins, always a
        # visible window, one Safari.
        caps = Capabilities(
            real_session=True,
            stealth=False,
            headless=False,
            annotated_screenshots=False,
            js_eval=True,
            cross_engine="safari",
            concurrent_sessions=1,
        )
    elif backend is BackendType.EXTENSION_ATTACH:
        # The user's own Firefox/Zen through the bridge extension: real session, visible, one
        # extension connection.
        caps = Capabilities(
            real_session=True,
            stealth=False,
            headless=False,
            annotated_screenshots=False,
            js_eval=True,
            cross_engine="firefox",
            concurrent_sessions=1,
        )
    else:  # pragma: no cover - exhaustive over BackendType
        raise ValueError(f"no capability mapping for backend {backend!r}")

    caps.check_consistency()
    return caps


def assert_capabilities(caps: Capabilities, required: list[str], backend: str) -> None:
    """Raise :class:`UnsupportedCapability` if any required capability is absent.

    This is the enforcement point behind the spec's headline example: an agent that asks
    for ``real_session`` on a fresh backend gets a structured refusal, never a silent
    fresh session. The MCP ``use_profile`` tool and CLI route capability requests here.
    """
    for cap in required:
        if not getattr(caps, cap, False):
            raise UnsupportedCapability(
                capability=cap,
                backend=backend,
                hint=CAPABILITY_HINTS.get(cap, f"capability {cap!r} is not available here"),
            )
