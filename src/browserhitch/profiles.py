"""The Profile / Identity Manager — load, resolve, and *validate* named profiles.

This is the differentiator: one place that names and validates every backend binding, so
the agent-facing contract behaves identically regardless of which backend a profile selects.

The cardinal validation rule (build spec §7): config keys must never silently override a
hard capability. The clearest example — ``real_session = true`` is only honest for
``chromium_attach``; on any other backend it is **rejected at load time**, not ignored.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from browserhitch.models import (
    LAUNCH_ENGINES,
    STEALTH_ENGINES,
    BackendType,
    Profile,
)

#: Env var that overrides the default config path.
CONFIG_ENV = "BROWSERHITCH_CONFIG"

DEFAULT_SNAPSHOT_MAX_CHARS = 8000

# Keys consumed directly off a [profiles.<name>] table; anything else lands in Profile.extra.
_KNOWN_PROFILE_KEYS = frozenset(
    {
        "backend",
        "engine",
        "persistent",
        "user_data_dir",
        "cdp_url",
        "launch_hint",
        "headless",
        "fingerprint_os",
        "fingerprint_seed",
        "real_session",
    }
)


class ProfileError(ValueError):
    """Raised for any malformed config or invalid profile. Message is user-facing."""


@dataclass(frozen=True)
class Config:
    """Parsed ``browserhitch.toml`` — defaults plus the resolved profile table."""

    default_profile: str
    snapshot_max_chars: int
    profiles: dict[str, Profile]
    source: Path | None = None
    # Folders the agent may upload files from (upload tool). Empty = uploads refused: a page
    # could otherwise talk the agent into uploading, say, ~/.ssh keys.
    upload_dirs: tuple[str, ...] = ()

    def get(self, name: str) -> Profile:
        try:
            return self.profiles[name]
        except KeyError:
            known = ", ".join(sorted(self.profiles)) or "(none)"
            raise ProfileError(f"unknown profile {name!r}; defined profiles: {known}") from None

    def default(self) -> Profile:
        return self.get(self.default_profile)


def default_config_path() -> Path:
    """Resolve the config path: ``$BROWSERHITCH_CONFIG`` then ``~/.config/browserhitch/...``."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "browserhitch" / "browserhitch.toml"


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load and fully validate a config file.

    Raises :class:`ProfileError` (with an actionable message) on a missing file, malformed
    TOML, unknown backend, missing required keys, or any dishonest capability override.
    """
    cfg_path = Path(path).expanduser() if path is not None else default_config_path()
    if not cfg_path.is_file():
        raise ProfileError(
            f"config not found at {cfg_path}. Copy browserhitch.example.toml there, or set "
            f"{CONFIG_ENV}=/path/to/browserhitch.toml."
        )
    try:
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"invalid TOML in {cfg_path}: {exc}") from exc

    defaults = raw.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ProfileError("[defaults] must be a table")
    snapshot_max_chars = defaults.get("snapshot_max_chars", DEFAULT_SNAPSHOT_MAX_CHARS)
    if not isinstance(snapshot_max_chars, int) or snapshot_max_chars <= 0:
        raise ProfileError("defaults.snapshot_max_chars must be a positive integer")

    upload_dirs = defaults.get("upload_dirs", [])
    if not isinstance(upload_dirs, list) or not all(isinstance(d, str) for d in upload_dirs):
        raise ProfileError("defaults.upload_dirs must be a list of folder paths")

    raw_profiles = raw.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ProfileError("[profiles] must be a table of named profiles")

    profiles: dict[str, Profile] = {}
    for name, table in raw_profiles.items():
        if not isinstance(table, dict):
            raise ProfileError(f"profile {name!r} must be a table")
        profiles[name] = _parse_profile(name, table)

    default_profile = defaults.get("profile")
    if default_profile is None:
        raise ProfileError("defaults.profile is required (name of the profile to use by default)")
    if default_profile not in profiles:
        raise ProfileError(
            f"defaults.profile = {default_profile!r} is not a defined profile "
            f"({', '.join(sorted(profiles)) or 'none defined'})"
        )

    return Config(
        default_profile=default_profile,
        snapshot_max_chars=snapshot_max_chars,
        profiles=profiles,
        source=cfg_path,
        upload_dirs=tuple(upload_dirs),
    )


def _parse_profile(name: str, table: dict[str, Any]) -> Profile:
    backend_raw = table.get("backend")
    if backend_raw is None:
        raise ProfileError(f"profile {name!r}: missing required key 'backend'")
    try:
        backend = BackendType(backend_raw)
    except ValueError:
        valid = ", ".join(b.value for b in BackendType)
        raise ProfileError(
            f"profile {name!r}: unknown backend {backend_raw!r} (valid: {valid})"
        ) from None

    engine = table.get("engine")
    # Default headless is True except for Safari, which physically cannot be headless, and for
    # stealth, where headless is the strongest bot tell (in the bench, headless Chromium engines
    # failed all 7 detectors and the same engines headed passed 6-7 of 7).
    headless = table.get(
        "headless",
        backend
        not in (
            BackendType.SAFARI,
            BackendType.SAFARI_ATTACH,
            BackendType.EXTENSION_ATTACH,
            BackendType.STEALTH,
        ),
    )
    real_session = table.get("real_session")

    extra = {k: v for k, v in table.items() if k not in _KNOWN_PROFILE_KEYS}

    profile = Profile(
        name=name,
        backend=backend,
        engine=engine,
        persistent=bool(table.get("persistent", False)),
        user_data_dir=table.get("user_data_dir"),
        cdp_url=table.get("cdp_url"),
        launch_hint=table.get("launch_hint"),
        headless=headless,
        fingerprint_os=table.get("fingerprint_os"),
        fingerprint_seed=table.get("fingerprint_seed"),
        real_session_override=real_session,
        extra=extra,
    )
    _validate_profile(profile)
    return profile


def _validate_profile(p: Profile) -> None:
    """Per-backend validation. Rejects anything that would mislead the agent."""
    # The honesty rule: real_session may only be truthy on an attach backend.
    attach = (BackendType.CHROMIUM_ATTACH, BackendType.SAFARI_ATTACH, BackendType.EXTENSION_ATTACH)
    if p.real_session_override and p.backend not in attach:
        raise ProfileError(
            f"profile {p.name!r}: real_session = true is only valid for an attach backend "
            f"(chromium_attach, safari_attach, extension_attach); {p.backend.value} can never "
            f"have your logged-in session."
        )

    if p.backend is BackendType.PLAYWRIGHT_LAUNCH:
        if p.engine is None:
            raise ProfileError(
                f"profile {p.name!r}: playwright_launch requires 'engine' "
                f"({', '.join(sorted(LAUNCH_ENGINES))})"
            )
        if p.engine not in LAUNCH_ENGINES:
            raise ProfileError(
                f"profile {p.name!r}: invalid engine {p.engine!r} for playwright_launch "
                f"(valid: {', '.join(sorted(LAUNCH_ENGINES))})"
            )
        if p.persistent and not p.user_data_dir:
            raise ProfileError(
                f"profile {p.name!r}: persistent = true requires 'user_data_dir' "
                f"(a persistent context needs a directory; without one it would silently run "
                f"ephemeral)"
            )
        _reject_headless_virtual(p)

    elif p.backend is BackendType.CHROMIUM_ATTACH:
        from browserhitch.attach_discovery import KNOWN_BROWSERS

        browser = p.extra.get("browser")
        if browser is not None and browser not in KNOWN_BROWSERS:
            raise ProfileError(
                f"profile {p.name!r}: unknown browser {browser!r} "
                f"(valid: {', '.join(sorted(KNOWN_BROWSERS))})"
            )
        if not (p.cdp_url or browser or p.user_data_dir):
            raise ProfileError(
                f"profile {p.name!r}: chromium_attach needs 'browser' (attach to your running "
                f"{'/'.join(KNOWN_BROWSERS)}) or 'cdp_url' (e.g. http://127.0.0.1:9222)"
            )
        _reject_headless_virtual(p)

    elif p.backend is BackendType.STEALTH:
        if p.engine is None:
            raise ProfileError(
                f"profile {p.name!r}: stealth requires 'engine' "
                f"({', '.join(sorted(STEALTH_ENGINES))})"
            )
        if p.engine not in STEALTH_ENGINES:
            raise ProfileError(
                f"profile {p.name!r}: invalid stealth engine {p.engine!r} "
                f"(valid: {', '.join(sorted(STEALTH_ENGINES))})"
            )
        if isinstance(p.headless, str) and p.headless != "virtual":
            raise ProfileError(
                f'profile {p.name!r}: stealth headless must be true, false, or "virtual"'
            )

    elif p.backend is BackendType.SAFARI_ATTACH:
        if p.headless is True:
            raise ProfileError(
                f"profile {p.name!r}: safari_attach drives your visible Safari; "
                f"it is never headless"
            )
        host = p.extra.get("ssh_host")
        if host is not None and not isinstance(host, str):
            raise ProfileError(f"profile {p.name!r}: ssh_host must be a string like 'user@host'")

    elif p.backend is BackendType.EXTENSION_ATTACH:
        port = p.extra.get("port", 8932)
        if not isinstance(port, int) or not 0 < port < 65536:
            raise ProfileError(f"profile {p.name!r}: port must be a TCP port number")

    elif p.backend is BackendType.SAFARI:
        # Safari is macOS-only and never headless; enforced in capabilities() and preflight.
        # Reject any config that pretends otherwise (an unset value defaults to False above).
        if p.headless is not False:
            raise ProfileError(
                f"profile {p.name!r}: Safari cannot run headless (a visible window is required)"
            )


def _reject_headless_virtual(p: Profile) -> None:
    if isinstance(p.headless, str):
        raise ProfileError(
            f"profile {p.name!r}: headless must be true or false for {p.backend.value} "
            f'("virtual" is a stealth/Camoufox-only mode)'
        )
