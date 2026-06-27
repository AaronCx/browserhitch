"""The Backend Contract / Parity Suite — every backend runs it and must pass identically.

If two backends behave differently for the agent, that is a bug, not a feature. The suite is
parametrized over every registered backend (skipping ones whose preconditions aren't met) and
drives a local fixture app so it never depends on the live internet.

Highest-priority tests (they catch the dangerous bugs):
  * ``test_ref_stability`` (#2) — a flaky ref silently misdirects the agent's clicks.
  * ``test_no_silent_degradation`` (#8) — a fresh session handed out for a real one is the
    single most misleading failure mode.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
import pytest_asyncio

from browserhitch.backends.base import Backend
from browserhitch.backends.factory import create_backend
from browserhitch.capabilities import UnsupportedCapability, assert_capabilities
from browserhitch.models import Snapshot

from .registry import BackendSpec, backend_specs

SPECS = backend_specs()


@dataclass
class Started:
    backend: Backend
    spec: BackendSpec


def _find_ref(snap: Snapshot, role: str, name_contains: str) -> str:
    for node in snap.nodes:
        if node.role == role and name_contains.lower() in node.name.lower():
            return node.ref
    raise AssertionError(f"no {role!r} containing {name_contains!r} in snapshot; saw:\n{snap.text}")


@pytest.fixture(params=SPECS, ids=[s.id for s in SPECS])
def spec(request: pytest.FixtureRequest) -> Iterator[BackendSpec]:
    spec: BackendSpec = request.param
    reason = spec.skip_reason()
    if reason:
        pytest.skip(reason)
    yield spec


@pytest_asyncio.fixture
async def started(spec: BackendSpec, cdp_endpoint: str | None) -> AsyncIterator[Started]:
    cdp_url = cdp_endpoint if spec.needs_cdp else None
    if spec.needs_cdp and not cdp_url:
        pytest.skip(f"{spec.id}: no CDP endpoint available")
    profile = spec.make_profile(cdp_url)
    backend = create_backend(profile)
    try:
        await backend.start(profile)
    except Exception as exc:  # pragma: no cover - environment dependent
        await backend.stop()
        pytest.skip(f"{spec.id}: cannot start backend: {exc}")
    try:
        yield Started(backend=backend, spec=spec)
    finally:
        await backend.stop()


@pytest_asyncio.fixture
async def app(started: Started, fixture_server: str) -> AsyncIterator[tuple[Started, str]]:
    await started.backend.goto(f"{fixture_server}/index.html")
    yield started, fixture_server


# ---- #1 navigation -----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_goto_reaches_fixture(app: tuple[Started, str]) -> None:
    started, base = app
    info = await started.backend.page_info()
    assert info.url == f"{base}/index.html"
    assert info.ready_state in {"interactive", "complete"}


@pytest.mark.asyncio
async def test_navigation_history(app: tuple[Started, str]) -> None:
    started, base = app
    be = started.backend
    await be.goto(f"{base}/page2.html")
    assert (await be.page_info()).url.endswith("page2.html")

    if not be.capabilities().history_nav:
        # A backend that cannot navigate history must refuse loudly, never silently no-op
        # (Camoufox's patched Firefox is the case in point).
        with pytest.raises(UnsupportedCapability) as excinfo:
            await be.back()
        assert excinfo.value.to_error()["capability"] == "history_nav"
        return

    back = await be.back()
    assert back.url.endswith("index.html")
    fwd = await be.forward()
    assert fwd.url.endswith("page2.html")


# ---- #2 ref stability (HIGHEST PRIORITY) -------------------------------------------------
@pytest.mark.asyncio
async def test_ref_stability(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    snap1 = await be.snapshot()
    snap2 = await be.snapshot()
    assert snap1.nodes, "snapshot returned no nodes"
    # The same ref set, and each ref resolves to the same element (same role/name/value).
    assert snap1.ref_set() == snap2.ref_set()
    by_ref_1 = {n.ref: (n.role, n.name, n.value) for n in snap1.nodes}
    by_ref_2 = {n.ref: (n.role, n.name, n.value) for n in snap2.nodes}
    assert by_ref_1 == by_ref_2
    # And the page's actionable controls are actually present and addressable.
    assert _find_ref(snap1, "textbox", "your name")
    assert _find_ref(snap1, "button", "add greeting")


# ---- #3 click mutates observable state ---------------------------------------------------
@pytest.mark.asyncio
async def test_click_mutates_state(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    assert "Hello," not in (await be.read_text())
    snap = await be.snapshot()
    await be.click(_find_ref(snap, "button", "add greeting"))
    text = await be.read_text()
    assert "Hello, stranger!" in text


# ---- #4 type / fill / select reflected in the next snapshot ------------------------------
@pytest.mark.asyncio
async def test_fill_and_type_reflected(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    name_ref = _find_ref(await be.snapshot(), "textbox", "your name")

    await be.fill(name_ref, "Ada")
    node = _node(await be.snapshot(), name_ref)
    assert node.value == "Ada"

    await be.fill(name_ref, "")
    await be.type(name_ref, "Bob")
    node = _node(await be.snapshot(), name_ref)
    assert node.value == "Bob"


@pytest.mark.asyncio
async def test_select_reflected(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    color_ref = _find_ref(await be.snapshot(), "combobox", "colour")
    await be.select(color_ref, "green")
    node = _node(await be.snapshot(), color_ref)
    assert node.value == "green"


# ---- #5 read_text ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_read_text(app: tuple[Started, str]) -> None:
    started, _ = app
    assert "Fixture ready." in (await started.backend.read_text())


# ---- #6 tabs round-trip ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tabs_roundtrip(app: tuple[Started, str]) -> None:
    started, base = app
    be = started.backend
    first = await be.tabs()
    assert len(first) == 1
    first_id = first[0].tab_id

    opened = await be.new_tab(f"{base}/page2.html")
    assert len(await be.tabs()) == 2
    assert opened.url.endswith("page2.html")

    await be.switch_tab(first_id)
    active = [t for t in await be.tabs() if t.active]
    assert len(active) == 1 and active[0].tab_id == first_id

    await be.close_tab(opened.tab_id)
    remaining = await be.tabs()
    assert len(remaining) == 1
    assert remaining[0].tab_id == first_id


# ---- #7 capabilities internally consistent -----------------------------------------------
@pytest.mark.asyncio
async def test_capabilities_consistent(started: Started) -> None:
    caps = started.backend.capabilities()
    caps.check_consistency()  # raises if dishonest
    assert caps.real_session is started.spec.expect_real_session
    assert caps.stealth is started.spec.expect_stealth
    assert caps.headless is started.spec.expect_headless
    # The cardinal invariant: only the chromium attach backend may claim a real session.
    if caps.real_session:
        assert started.backend.name == "chromium_attach"


# ---- #8 no silent degradation (HIGHEST PRIORITY) -----------------------------------------
@pytest.mark.asyncio
async def test_no_silent_degradation(started: Started) -> None:
    be = started.backend
    caps = be.capabilities()
    if not caps.real_session:
        with pytest.raises(UnsupportedCapability) as excinfo:
            assert_capabilities(caps, ["real_session"], backend=be.name)
        err = excinfo.value.to_error()
        assert err["error"] == "unsupported_capability"
        assert err["capability"] == "real_session"
        assert err["backend"] == be.name
        assert err["hint"]
    else:
        # A genuine real-session backend must NOT raise for the same request.
        assert_capabilities(caps, ["real_session"], backend=be.name)


# ---- stale / bogus refs fail fast and clearly (not a 30s hang) ---------------------------
@pytest.mark.asyncio
async def test_stale_ref_fails_fast(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    await be.snapshot()
    with pytest.raises(ValueError, match="snapshot"):
        await be.click("@e99999")


def _node(snap: Snapshot, ref: str):
    for node in snap.nodes:
        if node.ref == ref:
            return node
    raise AssertionError(f"ref {ref!r} not found in snapshot:\n{snap.text}")
