"""Tests for capability negotiation and honesty enforcement."""

from __future__ import annotations

import pytest

from browserhitch.capabilities import (
    Capabilities,
    UnsupportedCapability,
    assert_capabilities,
    capabilities_for_profile,
)
from browserhitch.models import BackendType, Profile


def _profile(backend: BackendType, **kw: object) -> Profile:
    return Profile(name="t", backend=backend, **kw)  # type: ignore[arg-type]


def test_launch_caps_are_fresh_and_non_real() -> None:
    caps = capabilities_for_profile(_profile(BackendType.PLAYWRIGHT_LAUNCH, engine="chromium"))
    assert caps.real_session is False
    assert caps.stealth is False
    assert caps.cross_engine == "chromium"
    assert caps.annotated_screenshots is True  # chromium has the CDP path
    assert caps.concurrent_sessions > 1


def test_launch_annotated_screenshots_only_on_chromium() -> None:
    ff = capabilities_for_profile(_profile(BackendType.PLAYWRIGHT_LAUNCH, engine="firefox"))
    wk = capabilities_for_profile(_profile(BackendType.PLAYWRIGHT_LAUNCH, engine="webkit"))
    assert ff.annotated_screenshots is False
    assert wk.annotated_screenshots is False
    assert ff.cross_engine == "firefox"
    assert wk.cross_engine == "webkit"


def test_attach_is_the_only_real_session() -> None:
    caps = capabilities_for_profile(
        _profile(BackendType.CHROMIUM_ATTACH, cdp_url="http://127.0.0.1:9222")
    )
    assert caps.real_session is True
    assert caps.stealth is False
    assert caps.cross_engine == "chromium"


def test_stealth_is_not_a_real_session() -> None:
    caps = capabilities_for_profile(_profile(BackendType.STEALTH, engine="camoufox"))
    assert caps.stealth is True
    assert caps.real_session is False
    assert caps.cross_engine == "camoufox"


def test_stealth_invisible_playwright_maps_to_firefox_engine() -> None:
    caps = capabilities_for_profile(_profile(BackendType.STEALTH, engine="invisible_playwright"))
    assert caps.cross_engine == "firefox"
    assert caps.stealth is True


def test_stealth_camoucat_is_its_own_patched_firefox() -> None:
    caps = capabilities_for_profile(_profile(BackendType.STEALTH, engine="camoucat"))
    assert caps.cross_engine == "camoucat"
    assert caps.stealth is True
    assert caps.real_session is False
    assert caps.annotated_screenshots is False
    assert caps.history_nav is True  # unlike Camoufox, Camoucat navigates session history


def test_stealth_patchright_maps_to_chromium_engine() -> None:
    caps = capabilities_for_profile(_profile(BackendType.STEALTH, engine="patchright"))
    assert caps.cross_engine == "chromium"
    assert caps.stealth is True
    assert caps.real_session is False  # undetected automation is still a fresh session
    assert caps.annotated_screenshots is True
    assert caps.history_nav is True


def test_stealth_nodriver_maps_to_chromium_engine() -> None:
    caps = capabilities_for_profile(_profile(BackendType.STEALTH, engine="nodriver"))
    assert caps.cross_engine == "chromium"
    assert caps.stealth is True
    assert caps.real_session is False  # nodriver launches a fresh Chrome profile, not yours


def test_safari_caps_encode_its_physics() -> None:
    caps = capabilities_for_profile(_profile(BackendType.SAFARI, headless=False))
    assert caps.headless is False
    assert caps.concurrent_sessions == 1
    assert caps.real_session is False
    assert caps.cross_engine == "safari"


def test_check_consistency_rejects_real_stealth() -> None:
    bad = Capabilities(
        real_session=True,
        stealth=True,
        headless=True,
        annotated_screenshots=False,
        js_eval=True,
        cross_engine="chromium",
        concurrent_sessions=1,
    )
    with pytest.raises(ValueError, match="mutually exclusive"):
        bad.check_consistency()


def test_check_consistency_rejects_headless_safari() -> None:
    bad = Capabilities(
        real_session=False,
        stealth=False,
        headless=True,
        annotated_screenshots=False,
        js_eval=True,
        cross_engine="safari",
        concurrent_sessions=1,
    )
    with pytest.raises(ValueError, match="cannot run headless"):
        bad.check_consistency()


def test_check_consistency_rejects_real_session_off_the_attach_engines() -> None:
    bad = Capabilities(
        real_session=True,
        stealth=False,
        headless=True,
        annotated_screenshots=False,
        js_eval=True,
        cross_engine="webkit",
        concurrent_sessions=1,
    )
    with pytest.raises(ValueError, match="only honest for the attach backends"):
        bad.check_consistency()


def test_assert_capabilities_raises_structured_error() -> None:
    caps = capabilities_for_profile(_profile(BackendType.PLAYWRIGHT_LAUNCH, engine="chromium"))
    with pytest.raises(UnsupportedCapability) as excinfo:
        assert_capabilities(caps, ["real_session"], backend="playwright_launch")
    err = excinfo.value.to_error()
    assert err == {
        "error": "unsupported_capability",
        "capability": "real_session",
        "backend": "playwright_launch",
        "hint": (
            "use an attach profile for logged-in sessions: chromium_attach (Chrome/Edge/Brave), "
            "safari_attach, or extension_attach (Firefox/Zen)"
        ),
    }


def test_safari_attach_is_a_visible_real_session() -> None:
    caps = capabilities_for_profile(_profile(BackendType.SAFARI_ATTACH, headless=False))
    caps.check_consistency()
    assert caps.real_session is True and caps.headless is False
    assert caps.cross_engine == "safari" and caps.concurrent_sessions == 1


def test_assert_capabilities_passes_when_present() -> None:
    caps = capabilities_for_profile(
        _profile(BackendType.CHROMIUM_ATTACH, cdp_url="http://127.0.0.1:9222")
    )
    # Should not raise — attach genuinely has the real session.
    assert_capabilities(caps, ["real_session"], backend="chromium_attach")
