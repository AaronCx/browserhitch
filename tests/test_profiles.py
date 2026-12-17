"""Tests for the Profile / Identity Manager — load, resolve, validate."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from browserhitch.models import BackendType
from browserhitch.profiles import (
    CONFIG_ENV,
    ProfileError,
    default_config_path,
    load_config,
)


def test_example_config_loads(example_config_path: Path) -> None:
    config = load_config(example_config_path)
    assert config.default_profile == "scratch"
    assert config.snapshot_max_chars == 8000
    # Every backend kind is represented in the example config.
    backends = {p.backend for p in config.profiles.values()}
    assert backends == set(BackendType)


def test_default_profile_resolves(example_config_path: Path) -> None:
    config = load_config(example_config_path)
    default = config.default()
    assert default.name == "scratch"
    assert default.backend is BackendType.PLAYWRIGHT_LAUNCH
    assert default.engine == "chromium"


def test_unknown_profile_raises(example_config_path: Path) -> None:
    config = load_config(example_config_path)
    with pytest.raises(ProfileError, match="unknown profile"):
        config.get("does-not-exist")


def test_missing_config_file_has_actionable_message(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="config not found"):
        load_config(tmp_path / "nope.toml")


def test_missing_backend_key(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "x"
        [profiles.x]
        engine = "chromium"
        """
    )
    with pytest.raises(ProfileError, match="missing required key 'backend'"):
        load_config(path)


def test_unknown_backend(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "x"
        [profiles.x]
        backend = "telepathy"
        """
    )
    with pytest.raises(ProfileError, match="unknown backend"):
        load_config(path)


def test_chromium_attach_requires_a_browser_or_cdp_url(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "chromium_attach"
        """
    )
    with pytest.raises(ProfileError, match="needs 'browser'.*or 'cdp_url'"):
        load_config(path)


def test_playwright_launch_requires_valid_engine(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "playwright_launch"
        engine = "lynx"
        """
    )
    with pytest.raises(ProfileError, match="invalid engine"):
        load_config(path)


def test_persistent_requires_user_data_dir(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "playwright_launch"
        engine = "chromium"
        persistent = true
        """
    )
    with pytest.raises(ProfileError, match="persistent = true requires 'user_data_dir'"):
        load_config(path)


def test_stealth_requires_engine(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "stealth"
        """
    )
    with pytest.raises(ProfileError, match="stealth requires 'engine'"):
        load_config(path)


def test_real_session_true_on_stealth_is_rejected(make_config: Callable[[str], Path]) -> None:
    """The cardinal honesty rule: config can never grant real_session to a non-attach backend."""
    path = make_config(
        """
        [defaults]
        profile = "sneaky"
        [profiles.sneaky]
        backend = "stealth"
        engine = "camoufox"
        real_session = true
        """
    )
    with pytest.raises(ProfileError, match="real_session = true is only valid"):
        load_config(path)


def test_real_session_true_on_attach_is_allowed(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "real"
        [profiles.real]
        backend = "chromium_attach"
        cdp_url = "http://127.0.0.1:9222"
        real_session = true
        """
    )
    config = load_config(path)
    assert config.get("real").real_session_override is True


def test_virtual_headless_rejected_on_launch(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "playwright_launch"
        engine = "chromium"
        headless = "virtual"
        """
    )
    with pytest.raises(ProfileError, match="headless must be true or false"):
        load_config(path)


def test_safari_cannot_be_headless(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "s"
        [profiles.s]
        backend = "safari"
        headless = true
        """
    )
    with pytest.raises(ProfileError, match="Safari cannot run headless"):
        load_config(path)


def test_safari_defaults_to_non_headless(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "s"
        [profiles.s]
        backend = "safari"
        """
    )
    config = load_config(path)
    assert config.get("s").headless is False


def test_default_profile_must_exist(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "ghost"
        [profiles.real]
        backend = "playwright_launch"
        engine = "chromium"
        """
    )
    with pytest.raises(ProfileError, match="is not a defined profile"):
        load_config(path)


def test_extra_keys_land_in_extra(make_config: Callable[[str], Path]) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "playwright_launch"
        engine = "chromium"
        future_knob = "experimental"
        """
    )
    config = load_config(path)
    assert config.get("a").extra == {"future_knob": "experimental"}


def test_env_override_config_path(
    make_config: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make_config(
        """
        [defaults]
        profile = "a"
        [profiles.a]
        backend = "playwright_launch"
        engine = "chromium"
        """
    )
    monkeypatch.setenv(CONFIG_ENV, str(path))
    assert default_config_path() == path
    config = load_config()  # no explicit path → uses env override
    assert config.default_profile == "a"


def test_stealth_defaults_to_headed(make_config: Callable[[str], Path]) -> None:
    """Headless is the strongest bot tell, so a stealth profile is headed unless it says not."""
    path = make_config(
        """
        [defaults]
        profile = "s"
        [profiles.s]
        backend = "stealth"
        engine = "patchright"
        [profiles.h]
        backend = "stealth"
        engine = "patchright"
        headless = true
        [profiles.p]
        backend = "playwright_launch"
        engine = "chromium"
        """
    )
    cfg = load_config(path)
    assert cfg.get("s").headless is False
    assert cfg.get("h").headless is True
    assert cfg.get("p").headless is True  # non-stealth defaults are unchanged


def test_attach_by_browser_name(make_config: Callable[[str], Path]) -> None:
    cfg = load_config(
        make_config(
            """
            [defaults]
            profile = "me"
            [profiles.me]
            backend = "chromium_attach"
            browser = "edge"
            """
        )
    )
    assert cfg.get("me").extra["browser"] == "edge"
    with pytest.raises(ProfileError, match="unknown browser"):
        load_config(
            make_config(
                """
                [defaults]
                profile = "me"
                [profiles.me]
                backend = "chromium_attach"
                browser = "netscape"
                """
            )
        )
