"""Construct the right :class:`Backend` for a resolved profile.

One place maps ``BackendType`` → concrete backend. Each phase wires in one more branch; until
a backend exists, requesting it fails loudly with an actionable message rather than degrading.
"""

from __future__ import annotations

from browserhitch.backends.base import Backend
from browserhitch.backends.chromium_attach import ChromiumAttachBackend
from browserhitch.backends.playwright_launch import PlaywrightLaunchBackend
from browserhitch.backends.stealth import StealthBackend
from browserhitch.models import BackendType, Profile

DEFAULT_SNAPSHOT_MAX_CHARS = 8000


def create_backend(
    profile: Profile, snapshot_max_chars: int = DEFAULT_SNAPSHOT_MAX_CHARS
) -> Backend:
    """Instantiate (but do not start) the backend a profile selects."""
    if profile.backend is BackendType.PLAYWRIGHT_LAUNCH:
        return PlaywrightLaunchBackend(snapshot_max_chars=snapshot_max_chars)
    if profile.backend is BackendType.CHROMIUM_ATTACH:
        return ChromiumAttachBackend(snapshot_max_chars=snapshot_max_chars)
    if profile.backend is BackendType.STEALTH:
        return StealthBackend(snapshot_max_chars=snapshot_max_chars)
    raise NotImplementedError(
        f"backend {profile.backend.value!r} (profile {profile.name!r}) is not wired yet; "
        f"it lands in a later build phase"
    )
