"""Safari capability assertions (run everywhere — no live Safari needed).

The full Safari parity run is gated on macOS + 'Allow Remote Automation' (it skips otherwise),
but the cardinal honesty fact — safaridriver spawns a fresh session and can never be your
signed-in Safari — must be asserted unconditionally.
"""

from __future__ import annotations

from browserhitch.capabilities import capabilities_for_profile
from browserhitch.models import BackendType, Profile


def test_safari_capabilities_encode_its_limits() -> None:
    caps = capabilities_for_profile(
        Profile(name="fresh-safari", backend=BackendType.SAFARI, headless=False)
    )
    # safaridriver spawns an isolated automation session — never your real, signed-in Safari.
    assert caps.real_session is False
    assert caps.headless is False  # a visible window is required
    assert caps.concurrent_sessions == 1
    assert caps.cross_engine == "safari"
    caps.check_consistency()  # internally consistent (raises if dishonest)
