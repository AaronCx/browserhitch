"""The ``browserhitch`` CLI — a thin tester for the same operations the MCP server exposes.

Phase 0 ships the profile-manager commands (``profiles list`` / ``profiles show``). The
navigation/observation/interaction commands are layered on in Phase 1 against the same
profile resolution, so the CLI and MCP server always agree on what a profile means.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from browserhitch import __version__
from browserhitch.capabilities import capabilities_as_dict, capabilities_for_profile
from browserhitch.profiles import ProfileError, load_config


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        default=None,
        help="path to browserhitch.toml (default: $BROWSERHITCH_CONFIG or "
        "~/.config/browserhitch/browserhitch.toml)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="browserhitch",
        description="Local-first browser capability bridge for AI agents (CLI tester).",
    )
    parser.add_argument("--version", action="version", version=f"browserhitch {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    profiles = sub.add_parser("profiles", help="inspect configured browser profiles")
    profiles_sub = profiles.add_subparsers(dest="profiles_command", required=True)

    p_list = profiles_sub.add_parser("list", help="list configured profiles")
    _add_config_arg(p_list)
    p_list.set_defaults(func=_cmd_profiles_list)

    p_show = profiles_sub.add_parser("show", help="show one profile and its capabilities")
    p_show.add_argument("name", help="profile name")
    _add_config_arg(p_show)
    p_show.set_defaults(func=_cmd_profiles_show)

    return parser


def _cmd_profiles_list(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    default = config.default_profile
    width = max((len(n) for n in config.profiles), default=4)
    print(f"profiles from {config.source}:")
    for name, profile in config.profiles.items():
        marker = "*" if name == default else " "
        engine = f" engine={profile.engine}" if profile.engine else ""
        print(f"  {marker} {name:<{width}}  backend={profile.backend.value}{engine}")
    print("\n(* = default profile)")
    return 0


def _cmd_profiles_show(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    profile = config.get(args.name)
    caps = capabilities_for_profile(profile)
    print(f"profile: {profile.name}")
    print(f"  backend:      {profile.backend.value}")
    if profile.engine:
        print(f"  engine:       {profile.engine}")
    print(f"  persistent:   {profile.persistent}")
    if profile.user_data_dir:
        print(f"  user_data_dir:{profile.user_data_dir}")
    if profile.cdp_url:
        print(f"  cdp_url:      {profile.cdp_url}")
    if profile.launch_hint:
        print(f"  launch_hint:  {profile.launch_hint}")
    print(f"  headless:     {profile.headless}")
    if profile.fingerprint_os or profile.fingerprint_seed is not None:
        print(f"  fingerprint:  os={profile.fingerprint_os} seed={profile.fingerprint_seed}")
    print("  capabilities:")
    for key, value in capabilities_as_dict(caps).items():
        print(f"    {key:<22} {value}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return int(result or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
