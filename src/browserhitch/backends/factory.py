"""Construct the right :class:`Backend` for a resolved profile.

One place maps ``BackendType`` → concrete backend. A backend that cannot run on the current
machine still constructs fine here; it fails loudly (with an actionable message) only at
``start()``, which is where preconditions like macOS-for-Safari are checked.
"""

from __future__ import annotations

from browserhitch.backends.base import Backend
from browserhitch.backends.chromium_attach import ChromiumAttachBackend
from browserhitch.backends.extension_attach import ExtensionAttachBackend
from browserhitch.backends.playwright_launch import PlaywrightLaunchBackend
from browserhitch.backends.safari import SafariBackend
from browserhitch.backends.safari_attach import SafariAttachBackend
from browserhitch.backends.stealth import StealthBackend
from browserhitch.models import BackendType, Profile

DEFAULT_SNAPSHOT_MAX_CHARS = 8000

_BACKENDS = {
    BackendType.PLAYWRIGHT_LAUNCH: PlaywrightLaunchBackend,
    BackendType.CHROMIUM_ATTACH: ChromiumAttachBackend,
    BackendType.STEALTH: StealthBackend,
    BackendType.SAFARI: SafariBackend,
    BackendType.SAFARI_ATTACH: SafariAttachBackend,
    BackendType.EXTENSION_ATTACH: ExtensionAttachBackend,
}


def create_backend(
    profile: Profile, snapshot_max_chars: int = DEFAULT_SNAPSHOT_MAX_CHARS
) -> Backend:
    """Instantiate (but do not start) the backend a profile selects."""
    if profile.backend is BackendType.STEALTH and profile.engine == "nodriver":
        # nodriver is not Playwright-based, so it has its own backend class.
        from browserhitch.backends.nodriver_backend import NodriverBackend

        return NodriverBackend(snapshot_max_chars=snapshot_max_chars)
    try:
        backend_cls = _BACKENDS[profile.backend]
    except KeyError:  # pragma: no cover - exhaustive over BackendType
        raise NotImplementedError(f"no backend for {profile.backend!r}") from None
    return backend_cls(snapshot_max_chars=snapshot_max_chars)
