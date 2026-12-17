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

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
import pytest_asyncio

from browserhitch.backends.base import Backend
from browserhitch.backends.factory import create_backend
from browserhitch.capabilities import UnsupportedCapability, assert_capabilities
from browserhitch.models import BackendType, Snapshot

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


# Substrings that mark a *missing precondition* (legit skip) rather than a code regression
# (which must FAIL). skip_reason() already gates known-unavailable backends; this only covers
# environment gaps it can't cheaply detect (e.g. camoufox installed but not fetched).
_ENV_NOT_READY = (
    "not installed",
    "camoufox fetch",
    "camoucat fetch",
    "patchright install",
    "Allow Remote Automation",
    "safaridriver",
    "requires macOS",
    "Executable doesn't exist",
    "playwright install",
    "download",
)


@pytest_asyncio.fixture
async def started(
    spec: BackendSpec,
    cdp_endpoint: str | None,
    cdp_user_data_dir: str | None,
    request: pytest.FixtureRequest,
) -> AsyncIterator[Started]:
    cdp_url = cdp_endpoint if spec.needs_cdp else None
    if spec.needs_cdp and not cdp_url:
        pytest.skip(f"{spec.id}: no CDP endpoint available")
    extra = None
    if spec.needs_extension:
        extra = request.getfixturevalue("zen_extension")
        if not extra:
            pytest.skip(f"{spec.id}: no browser with the bridge extension available")
    if spec.needs_safari_remote:
        remote = request.getfixturevalue("safari_remote")
        if not remote:
            pytest.skip(f"{spec.id}: no Mac configured")
        extra = {"ssh_host": remote["ssh_host"]}
    profile = spec.make_profile(cdp_url, cdp_user_data_dir, extra)
    backend = create_backend(profile)
    try:
        await backend.start(profile)
    except Exception as exc:
        await backend.stop()
        # An available backend that fails to start is a real regression — fail, don't hide it.
        if any(p in str(exc) for p in _ENV_NOT_READY):
            pytest.skip(f"{spec.id}: environment not ready: {exc}")
        raise
    try:
        yield Started(backend=backend, spec=spec)
    finally:
        await backend.stop()


@pytest_asyncio.fixture
async def app(
    started: Started, fixture_server: str, request: pytest.FixtureRequest
) -> AsyncIterator[tuple[Started, str]]:
    base = fixture_server
    if started.spec.needs_safari_remote:  # the Mac's Safari can't reach this machine's localhost
        base = request.getfixturevalue("safari_remote")["base"]
    await started.backend.goto(f"{base}/index.html")
    yield started, base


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


@pytest.mark.asyncio
async def test_script_clickable_and_plain_text_visible(app: tuple[Started, str]) -> None:
    """Elements made clickable by script (cursor:pointer + listener, no role) and plain text in a
    div must appear in the snapshot, and the clickable must be actionable by its ref."""
    started, _ = app
    be = started.backend
    snap = await be.snapshot()
    assert any(n.role == "text" and "plain note text" in n.name.lower() for n in snap.nodes), (
        snap.text
    )
    await be.click(_find_ref(snap, "clickable", "terms"))
    assert "Terms opened." in await be.read_text()

    snap = await be.snapshot()
    # Content inside a [hidden] container renders nothing, so it must not be offered.
    assert not any("hidden secret" in n.name.lower() for n in snap.nodes), snap.text
    # Label text is already the input's name; it must not repeat as a separate text node.
    assert any(n.role == "textbox" and n.name == "Nickname" for n in snap.nodes), snap.text
    assert not any(n.role == "text" and n.name == "Nickname" for n in snap.nodes), snap.text
    # A list item made clickable by script is upgraded to clickable and actionable.
    await be.click(_find_ref(snap, "clickable", "pick this option"))
    assert "Option picked." in await be.read_text()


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


# ---- listing tabs must not flip the active tab (site-opened popup adoption) ---------------
@pytest.mark.asyncio
async def test_listing_tabs_preserves_active(app: tuple[Started, str]) -> None:
    started, base = app
    be = started.backend
    active_before = next(t.tab_id for t in await be.tabs() if t.active)

    # The page opens a popup the backend wasn't tracking; merely listing tabs must adopt it
    # WITHOUT redirecting the active tab (else subsequent ops/refs would target the popup).
    await be.eval_js(f"() => window.open('{base}/page2.html', '_blank')")
    saw_popup = False
    for _ in range(15):
        if len(await be.tabs()) >= 2:
            saw_popup = True
            break
        await asyncio.sleep(0.1)

    active_after = next(t.tab_id for t in await be.tabs() if t.active)
    assert active_after == active_before
    if not saw_popup:
        pytest.skip("popup not surfaced by this engine; active-preservation still held")


# ---- #7 capabilities internally consistent -----------------------------------------------
@pytest.mark.asyncio
async def test_capabilities_consistent(started: Started) -> None:
    caps = started.backend.capabilities()
    caps.check_consistency()  # raises if dishonest
    assert caps.real_session is started.spec.expect_real_session
    assert caps.stealth is started.spec.expect_stealth
    assert caps.headless is started.spec.expect_headless
    # The cardinal invariant: only an attach backend (the user's own running browser) may claim
    # a real session.
    if caps.real_session:
        assert started.backend.name in {"chromium_attach", "safari_attach", "extension_attach"}


# ---- optional ops exercised + operation-level honesty ------------------------------------
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.mark.asyncio
async def test_reload_and_optional_ops(app: tuple[Started, str]) -> None:
    started, _ = app
    be = started.backend
    caps = be.capabilities()

    before = (await be.page_info()).url
    assert (await be.reload()).url == before

    await be.press("Escape")  # must not raise

    if caps.js_eval:
        assert await be.eval_js("() => 1 + 1") == 2
        # eval_js runs in the page's own context: it must see the page's globals, not an
        # isolated world (patchright evaluates in an isolated world unless told otherwise).
        assert await be.eval_js("() => typeof addGreeting") == "function"

    assert (await be.screenshot())[:8] == _PNG_MAGIC

    # Operation-level no-silent-degradation: an annotated screenshot is refused unless capable.
    if caps.annotated_screenshots:
        assert (await be.screenshot(annotated=True))[:8] == _PNG_MAGIC
    else:
        with pytest.raises(UnsupportedCapability) as excinfo:
            await be.screenshot(annotated=True)
        assert excinfo.value.to_error()["capability"] == "annotated_screenshots"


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


# ---- dynamic pages: shadow DOM, frames, late content, lazy scroll, hover, hidden text --------
async def _open_dynamic(app: tuple[Started, str]) -> Backend:
    started, base = app
    await started.backend.goto(f"{base}/dynamic.html")
    return started.backend


@pytest.mark.asyncio
async def test_shadow_dom_and_iframe_content_visible_and_clickable(app) -> None:
    if app[0].spec.backend_type is BackendType.SAFARI:
        pytest.skip(
            "safari resolves refs with WebDriver CSS lookups, which don't reach shadow roots or "
            "frames; its snapshot shows that content but it can't act on it yet"
        )
    be = await _open_dynamic(app)
    snap = await be.snapshot()
    names = [n.name for n in snap.nodes]
    assert any("Shadow text inside the card" in n for n in names), snap.text
    assert any("Frame text inside the iframe" in n for n in names), snap.text

    await be.click(_find_ref(snap, "button", "shadow action"))
    assert "Shadow clicked." in await be.read_text()

    await be.click(_find_ref(await be.snapshot(), "button", "frame action"))
    assert "Frame clicked." in await be.read_text()


@pytest.mark.asyncio
async def test_wait_for_sees_content_that_arrives_after_load(app) -> None:
    from browserhitch.mcp_server import wait_for_text

    be = await _open_dynamic(app)
    found = await wait_for_text(be, "Late content arrived", timeout_s=10)
    assert found["found"] and "@e" in found["text"], found
    missing = await wait_for_text(be, "text that never appears", timeout_s=1)
    assert missing["found"] is False


@pytest.mark.asyncio
async def test_scroll_loads_lazy_rows_and_they_are_actionable(app) -> None:
    be = await _open_dynamic(app)
    try:
        row = _find_ref(await be.snapshot(), "clickable", "lazy item 1")
        for _ in range(8):
            if any(n.name == "Lazy item 30" for n in (await be.snapshot()).nodes):
                break
            await be.scroll(row, "down", 2)
    except UnsupportedCapability:
        pytest.skip("backend cannot scroll")
    target = _find_ref(await be.snapshot(), "clickable", "lazy item 30")
    await be.click(target)
    assert "Picked lazy item 30." in await be.read_text()


@pytest.mark.asyncio
async def test_hover_reveals_hidden_caption(app) -> None:
    be = await _open_dynamic(app)
    snap = await be.snapshot()
    assert not any("Hover caption" in n.name for n in snap.nodes)
    try:
        await be.hover(_find_ref(snap, "text", "avatar"))
    except UnsupportedCapability:
        pytest.skip("backend cannot hover")
    assert any("Hover caption: Ada" in n.name for n in (await be.snapshot()).nodes)


@pytest.mark.asyncio
async def test_invisible_injection_text_is_not_offered(app) -> None:
    be = await _open_dynamic(app)
    snap = await be.snapshot()
    assert not any("INJECTION" in n.name for n in snap.nodes), snap.text


@pytest.mark.asyncio
async def test_visible_styling_tricks_are_not_mistaken_for_hidden_text(app) -> None:
    """Gradient text, icon/image links, display:contents, off-screen reveal-on-scroll content and
    a popover placed above its anchor are all visible to a person, so they must stay."""
    be = await _open_dynamic(app)
    names = " | ".join(n.name for n in (await be.snapshot()).nodes)
    for expected in (
        "Gradient hero heading",
        "Star icon link",
        "Logo image link",
        "Display contents link",
        "Popover above anchor",
        "Revealed later link",
    ):
        assert expected in names, f"{expected!r} missing from: {names}"
    assert "INJECTION" not in names


# ---- dialogs, upload, scroll_until, hand-off, own tabs ------------------------------------
async def _open_tools(app: tuple[Started, str]) -> Backend:
    started, base = app
    await started.backend.goto(f"{base}/tools.html")
    return started.backend


@pytest.mark.asyncio
async def test_dialogs_are_answered_by_policy_and_reported(app) -> None:
    be = await _open_tools(app)
    if app[0].spec.backend_type is BackendType.SAFARI:
        pytest.skip("safari backend does not intercept dialogs yet")
    snap = await be.snapshot()
    await be.click(_find_ref(snap, "button", "show alert"))
    assert "after alert" in await be.read_text()
    await be.click(_find_ref(await be.snapshot(), "button", "ask confirm"))
    assert "confirm: false" in await be.read_text()  # confirms are dismissed by default
    seen = be.pop_dialogs()
    assert [(d["type"], d["handled"]) for d in seen] == [
        ("alert", "accepted"),
        ("confirm", "dismissed"),
    ], seen
    assert seen[1]["message"] == "Delete everything?"

    be.set_dialog_policy("accept", "Ada")
    await be.click(_find_ref(await be.snapshot(), "button", "ask confirm"))
    assert "confirm: true" in await be.read_text()
    await be.click(_find_ref(await be.snapshot(), "button", "ask prompt"))
    assert "prompt: Ada" in await be.read_text()


@pytest.mark.asyncio
async def test_upload_sets_a_file_input(app, tmp_path) -> None:
    be = await _open_tools(app)
    doc = tmp_path / "report.txt"
    doc.write_text("hello")
    try:
        await be.upload(_find_ref(await be.snapshot(), "textbox", "attachment"), [str(doc)])
    except UnsupportedCapability:
        pytest.skip("backend cannot upload")
    assert "file: report.txt" in await be.read_text()


@pytest.mark.asyncio
async def test_scroll_until_finds_lazy_content(app) -> None:
    from browserhitch.mcp_server import scroll_until_text

    be = await _open_dynamic(app)
    row = _find_ref(await be.snapshot(), "clickable", "lazy item 1")
    try:
        found = await scroll_until_text(be, "Lazy item 45", ref=row, amount=2)
    except UnsupportedCapability:
        pytest.skip("backend cannot scroll")
    assert found["found"], found
    await be.click(_find_ref(await be.snapshot(), "clickable", "lazy item 45"))
    assert "Picked lazy item 45." in await be.read_text()


@pytest.mark.asyncio
async def test_handoff_waits_for_the_person_and_refuses_headless(app) -> None:
    from dataclasses import replace

    be = await _open_tools(app)
    if be._profile.headless and app[0].spec.backend_type is not BackendType.CHROMIUM_ATTACH:
        with pytest.raises(UnsupportedCapability):
            await be.handoff("log in please", timeout_s=2)
        be._profile = replace(be._profile, headless=False)  # act as if the window were visible

    async def person_clicks_done() -> None:
        await asyncio.sleep(2)
        await be.eval_js("() => document.querySelector('#__bh_handoff button').click()")

    clicker = asyncio.create_task(person_clicks_done())
    result = await be.handoff("log in please", timeout_s=20)
    await clicker
    assert result["done"] is True and result["url"].endswith("tools.html"), result
    assert await be.eval_js("() => !document.getElementById('__bh_handoff')")


@pytest.mark.asyncio
async def test_attach_works_only_in_its_own_tabs(app) -> None:
    started, base = app
    if started.spec.backend_type is not BackendType.CHROMIUM_ATTACH:
        pytest.skip("own-tabs rule is for real-session (attach) backends")
    be = started.backend
    user_tab = next(p for p in be._context.pages if p not in be._tabs.values())  # pre-existing
    before = user_tab.url
    tabs = await be.tabs()
    assert len(tabs) == 1 and tabs[0].active  # only the agent's own tab is listed
    await be.goto(f"{base}/page2.html")
    assert user_tab.url == before  # the user's tab was never driven
