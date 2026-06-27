"""Cross-engine snapshot normalization.

Different engines (chromium/firefox/webkit) expose different accessibility primitives, but the
agent-facing contract must not leak that: the *same* page must yield the *same* refs, roles, and
names regardless of engine. browserhitch guarantees this by computing the snapshot from one
injected DOM walk that runs identically everywhere — this test proves it end-to-end.

WebKit is labelled "webkit" here and everywhere; it is Playwright's patched WebKit, **not Safari**
(real Safari is the separate, macOS-only Phase 5 backend).
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from browserhitch.backends.factory import create_backend
from browserhitch.models import BackendType, Profile

from .registry import ENGINE_AVAILABLE

ENGINES = ("chromium", "firefox", "webkit")


@pytest_asyncio.fixture
async def _snapshot_shape(fixture_server: str):
    async def shape(engine: str) -> list[tuple[str, str, str]]:
        profile = Profile(
            name=f"xeng-{engine}",
            backend=BackendType.PLAYWRIGHT_LAUNCH,
            engine=engine,
            headless=True,
        )
        backend = create_backend(profile)
        await backend.start(profile)
        try:
            await backend.goto(f"{fixture_server}/index.html")
            snap = await backend.snapshot()
            return [(n.ref, n.role, n.name) for n in snap.nodes]
        finally:
            await backend.stop()

    return shape


@pytest.mark.asyncio
async def test_cross_engine_ref_normalization(_snapshot_shape) -> None:
    available = [e for e in ENGINES if ENGINE_AVAILABLE.get(e)]
    if len(available) < 2:
        pytest.skip(f"need >=2 launch engines installed; have {available}")

    shapes = {engine: await _snapshot_shape(engine) for engine in available}
    baseline_engine = available[0]
    baseline = shapes[baseline_engine]
    assert baseline, "baseline snapshot was empty"

    for engine in available[1:]:
        assert shapes[engine] == baseline, (
            f"{engine} produced different agent-facing refs than {baseline_engine}:\n"
            f"{baseline_engine}: {baseline}\n{engine}: {shapes[engine]}"
        )


@pytest.mark.parametrize("engine", ENGINES)
def test_webkit_is_never_labelled_safari(engine: str) -> None:
    from browserhitch.capabilities import capabilities_for_profile

    caps = capabilities_for_profile(
        Profile(name="t", backend=BackendType.PLAYWRIGHT_LAUNCH, engine=engine)
    )
    assert caps.cross_engine == engine
    assert caps.cross_engine != "safari"  # WebKit is WebKit, not Safari
