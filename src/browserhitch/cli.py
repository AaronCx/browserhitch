"""The ``browserhitch`` CLI — a thin tester for the same operations the MCP server exposes.

Commands:
  * ``profiles list`` / ``profiles show <name>`` — the profile/identity manager.
  * ``preflight`` — environment checks for the configured profiles.
  * ``open`` / ``snapshot`` — one-shot: start a profile, navigate, report, tear down.
  * ``run`` — execute a sequence of ops in one persistent session (the real parity tester, since
    a fresh launch backend cannot share state across separate CLI invocations).

Both the CLI and the MCP server resolve profiles and construct backends the same way, so they
never diverge on what a profile means.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Iterable, Sequence

from browserhitch import __version__
from browserhitch.backends.base import Backend
from browserhitch.backends.factory import create_backend
from browserhitch.capabilities import (
    UnsupportedCapability,
    capabilities_as_dict,
    capabilities_for_profile,
)
from browserhitch.models import PageInfo, Snapshot, TabInfo
from browserhitch.profiles import Config, ProfileError, load_config


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        default=None,
        help="path to browserhitch.toml (default: $BROWSERHITCH_CONFIG or "
        "~/.config/browserhitch/browserhitch.toml)",
    )


def _add_profile_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-p", "--profile", default=None, help="profile name (default: config's default profile)"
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

    p_pre = sub.add_parser("preflight", help="run environment checks for configured profiles")
    _add_config_arg(p_pre)
    p_pre.set_defaults(func=_cmd_preflight)

    p_open = sub.add_parser("open", help="start a profile, navigate to a URL, report, tear down")
    p_open.add_argument("url", help="URL to navigate to")
    _add_profile_arg(p_open)
    _add_config_arg(p_open)
    p_open.set_defaults(func=_cmd_open)

    p_snap = sub.add_parser("snapshot", help="start a profile, navigate, print the snapshot tree")
    p_snap.add_argument("url", help="URL to navigate to")
    _add_profile_arg(p_snap)
    _add_config_arg(p_snap)
    p_snap.set_defaults(func=_cmd_snapshot)

    p_run = sub.add_parser(
        "run",
        help="execute a sequence of ops in one session (script file, or '-' / omitted for stdin)",
    )
    p_run.add_argument("script", nargs="?", default="-", help="script path, or - for stdin")
    _add_profile_arg(p_run)
    _add_config_arg(p_run)
    p_run.set_defaults(func=_cmd_run)

    return parser


# --------------------------------------------------------------------- profiles commands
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


def _cmd_preflight(args: argparse.Namespace) -> int:
    from browserhitch.preflight import format_report, preflight

    config = load_config(args.config)
    checks = preflight(config)
    print(format_report(checks))
    return 0 if all(c.ok for c in checks) else 1


# --------------------------------------------------------------------- session commands
def _resolve(config: Config, name: str | None):
    return config.get(name) if name else config.default()


def _cmd_open(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    profile = _resolve(config, args.profile)

    async def run() -> None:
        backend = create_backend(profile, config.snapshot_max_chars)
        await backend.start(profile)
        try:
            info = await backend.goto(args.url)
            print(_format_result(info))
            print("capabilities:")
            for key, value in capabilities_as_dict(backend.capabilities()).items():
                print(f"  {key:<22} {value}")
        finally:
            await backend.stop()

    asyncio.run(run())
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    profile = _resolve(config, args.profile)

    async def run() -> None:
        backend = create_backend(profile, config.snapshot_max_chars)
        await backend.start(profile)
        try:
            await backend.goto(args.url)
            snap = await backend.snapshot()
            print(_format_result(snap))
        finally:
            await backend.stop()

    asyncio.run(run())
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    profile = _resolve(config, args.profile)
    if args.script in {"-", None}:
        steps = sys.stdin.read().splitlines()
    else:
        with open(args.script, encoding="utf-8") as fh:
            steps = fh.read().splitlines()

    async def run() -> None:
        backend = create_backend(profile, config.snapshot_max_chars)
        await backend.start(profile)
        try:
            await _execute_steps(backend, steps)
        finally:
            await backend.stop()

    asyncio.run(run())
    return 0


async def _execute_steps(backend: Backend, steps: Iterable[str]) -> None:
    for raw in steps:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        print(f"$ {line}")
        try:
            result = await _dispatch(backend, line)
        except UnsupportedCapability as exc:
            result = exc.to_error()
        except Exception as exc:  # noqa: BLE001 - tester loop: report the step and keep going
            result = {"error": "step_failed", "detail": str(exc)}
        print(_format_result(result))


async def _dispatch(backend: Backend, line: str):
    parts = line.split()
    cmd, rest = parts[0], parts[1:]
    match cmd:
        case "goto":
            return await backend.goto(rest[0])
        case "back":
            return await backend.back()
        case "forward":
            return await backend.forward()
        case "reload":
            return await backend.reload()
        case "snapshot":
            return await backend.snapshot()
        case "read-text" | "readtext":
            return await backend.read_text()
        case "page-info" | "pageinfo":
            return await backend.page_info()
        case "click":
            return await backend.click(rest[0])
        case "type":
            return await backend.type(rest[0], " ".join(rest[1:]))
        case "fill":
            return await backend.fill(rest[0], " ".join(rest[1:]))
        case "press":
            return await backend.press(rest[0])
        case "select":
            return await backend.select(rest[0], rest[1])
        case "tabs":
            return await backend.tabs()
        case "new-tab" | "newtab":
            return await backend.new_tab(rest[0] if rest else None)
        case "switch-tab" | "switchtab":
            return await backend.switch_tab(rest[0])
        case "close-tab" | "closetab":
            return await backend.close_tab(rest[0])
        case "eval-js" | "evaljs":
            return await backend.eval_js(" ".join(rest))
        case "screenshot":
            png = await backend.screenshot()
            path = rest[0] if rest else "screenshot.png"
            with open(path, "wb") as fh:
                fh.write(png)
            return f"wrote {len(png)} bytes to {path}"
        case "capabilities":
            return capabilities_as_dict(backend.capabilities())
        case _:
            raise ValueError(f"unknown command {cmd!r}")


def _format_result(result: object) -> str:
    if result is None:
        return "ok"
    if isinstance(result, Snapshot):
        head = f"{result.url} — {result.title}"
        suffix = "  (truncated)" if result.truncated else ""
        return f"{head}{suffix}\n{result.text}"
    if isinstance(result, PageInfo):
        return f"{result.url} | {result.title!r} | {result.ready_state}"
    if isinstance(result, TabInfo):
        flag = " *" if result.active else ""
        return f"{result.tab_id}{flag}  {result.url} — {result.title!r}"
    if isinstance(result, list):
        return "\n".join(_format_result(item) for item in result) if result else "(empty)"
    if isinstance(result, str):
        return result
    return str(result)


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
