"""Preflight and preload behaviour for the optional stealth engines (no browser launched)."""

from __future__ import annotations

import importlib
import importlib.util

import pytest

from browserhitch import preflight
from browserhitch.backends import stealth


def test_missing_stealth_package_fails_with_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a: None if name == "camoucat" else real_find_spec(name, *a),
    )
    check = preflight._check_stealth("cc", "camoucat")
    assert check.ok is False
    assert "camoucat not installed" in check.detail
    assert "--inexact --extra camoucat" in check.detail


def test_installed_or_packageless_stealth_engine_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object())
    assert preflight._check_stealth("pr", "patchright").ok is True
    # invisible_playwright needs no optional package at all.
    assert preflight._check_stealth("ip", "invisible_playwright").ok is True


def test_preload_imports_known_engines_and_ignores_missing_or_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported: list[str] = []

    def fake_import(name: str):
        imported.append(name)
        if name == "camoufox.async_api":
            raise ImportError("not installed")
        return object()

    monkeypatch.setattr(importlib, "import_module", fake_import)
    stealth.preload_engines(["camoufox", "camoucat", "patchright", "invisible_playwright", None])
    assert sorted(imported) == ["camoucat", "camoufox.async_api", "patchright.async_api"]


def test_headless_stealth_profile_gets_a_detection_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object())
    assert "headless is easy" in preflight._check_stealth("n", "nodriver", True).detail
    assert "headless" not in preflight._check_stealth("n", "nodriver", False).detail


def test_virtual_headless_is_not_flagged_where_it_is_headed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object())
    monkeypatch.setattr(preflight.sys, "platform", "linux")
    assert "headless" not in preflight._check_stealth("c", "camoucat", "virtual").detail
    monkeypatch.setattr(preflight.sys, "platform", "win32")
    assert "headless is easy" in preflight._check_stealth("c", "camoucat", "virtual").detail
