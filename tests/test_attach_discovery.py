"""DevToolsActivePort discovery for attaching to a user's running Chromium browser."""

from __future__ import annotations

import pytest

from browserhitch import preflight
from browserhitch.attach_discovery import AttachNotEnabled, discover_ws_endpoint
from browserhitch.models import BackendType, Profile


def test_reads_port_and_path(tmp_path) -> None:
    (tmp_path / "DevToolsActivePort").write_text("51234\n/devtools/browser/abc-123\n")
    assert discover_ws_endpoint("chrome", str(tmp_path)) == (
        "ws://127.0.0.1:51234/devtools/browser/abc-123"
    )


def test_missing_file_says_how_to_turn_it_on(tmp_path) -> None:
    with pytest.raises(AttachNotEnabled, match="edge://inspect/#remote-debugging"):
        discover_ws_endpoint("edge", str(tmp_path))


def test_garbage_file_is_rejected(tmp_path) -> None:
    (tmp_path / "DevToolsActivePort").write_text("not-a-port\n")
    with pytest.raises(AttachNotEnabled, match="unexpected contents"):
        discover_ws_endpoint("chrome", str(tmp_path))


def test_preflight_checks_the_file_without_connecting(tmp_path) -> None:
    profile = Profile(name="me", backend=BackendType.CHROMIUM_ATTACH, user_data_dir=str(tmp_path))
    assert preflight._check_chromium_attach("me", profile).ok is False
    (tmp_path / "DevToolsActivePort").write_text("9\n/devtools/browser/x\n")  # nothing listens
    check = preflight._check_chromium_attach("me", profile)
    assert check.ok and "will ask you to allow" in check.detail
