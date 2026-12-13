"""The ``browserhitch-mcp`` entry point — an MCP server over stdio.

Exposes the same operations as the CLI as MCP tools, against one active backend session. The
agent's loop is: ``use_profile`` → ``snapshot`` → act on refs → re-``snapshot``. Honesty is
enforced here: ``use_profile(require=[...])`` and any unsupported operation return the structured
``unsupported_capability`` error instead of silently doing something else.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import sys
from dataclasses import asdict, replace
from typing import Any

from browserhitch.backends.base import Backend
from browserhitch.capabilities import (
    UnsupportedCapability,
    assert_capabilities,
    capabilities_as_dict,
    capabilities_for_profile,
)
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.profiles import Config, ProfileError, load_config


class _NoActiveProfile(Exception):
    """Raised when an operation needs a started backend but none is active."""


class Session:
    """Holds the loaded config and the single active backend for one server process."""

    def __init__(self) -> None:
        self._config: Config | None = None
        self.backend: Backend | None = None
        self.profile: Profile | None = None

    def config(self) -> Config:
        if self._config is None:
            self._config = load_config()
        return self._config

    async def open(self, name: str | None, require: list[str] | None) -> dict[str, Any]:
        config = self.config()
        profile = config.get(name) if name else config.default()
        backend = _create_backend(profile, config.snapshot_max_chars)
        caps = capabilities_for_profile(profile)
        # Enforce requested capabilities BEFORE starting anything (no silent degradation).
        assert_capabilities(caps, require or [], backend.name)
        await self.close()
        try:
            await backend.start(profile)
        except BaseException:
            # A launch that fails partway can leave a driver/browser process behind; tear down
            # whatever did start before reporting the error.
            with contextlib.suppress(Exception):
                await backend.stop()
            raise
        self.backend = backend
        self.profile = profile
        return {
            "profile": profile.name,
            "backend": backend.name,
            "capabilities": capabilities_as_dict(caps),
        }

    async def close(self) -> None:
        if self.backend is not None:
            await self.backend.stop()
            self.backend = None
            self.profile = None

    def require_backend(self) -> Backend:
        if self.backend is None:
            raise _NoActiveProfile
        return self.backend


def _create_backend(profile: Profile, snapshot_max_chars: int) -> Backend:
    from browserhitch.backends.factory import create_backend

    return create_backend(profile, snapshot_max_chars)


def _page_info_dict(info: PageInfo) -> dict[str, Any]:
    return asdict(info)


def _snapshot_dict(snap: Snapshot) -> dict[str, Any]:
    return {
        "url": snap.url,
        "title": snap.title,
        "truncated": snap.truncated,
        # Every ref is already in ``text``. A separate per-node list duplicated it, was never
        # truncated, and made up 70-95% of each snapshot's tokens, so it is not returned.
        "text": snap.text,
    }


_FIND_LIMIT = 50


def _find_dict(snap: Snapshot, query: str) -> dict[str, Any]:
    """Elements whose name, value or role contains ``query`` (case-insensitive)."""
    from browserhitch.snapshot import render_nodes_text

    q = query.strip().lower()
    hits = [
        n
        for n in snap.nodes
        if q and (q in n.name.lower() or q in (n.value or "").lower() or q == n.role)
    ]
    shown = tuple(hits[:_FIND_LIMIT])
    return {
        "query": query,
        "matches": len(hits),
        "text": render_nodes_text(tuple(replace(n, depth=0) for n in shown)),
        "truncated": len(hits) > _FIND_LIMIT,
    }


def _tab_dict(tab: TabInfo) -> dict[str, Any]:
    return asdict(tab)


def build_server(*, close_on_disconnect: bool = True, **settings: Any):  # -> FastMCP
    """Construct the FastMCP server and register every tool against a fresh session.

    ``settings`` go to FastMCP (``host``/``port`` for the HTTP transport). Over stdio the client
    owns the process, so the browser is stopped when it disconnects. Over HTTP the lifespan hook
    runs per client session, and clients such as LM Studio reconnect every chat turn; stopping
    the browser there would lose the page between turns, so ``close_on_disconnect=False`` keeps
    one browser session for the life of the server process.
    """
    from mcp.server.fastmcp import FastMCP

    session = Session()

    @contextlib.asynccontextmanager
    async def lifespan(_server):  # noqa: ANN001, ANN202
        # Stop the active browser while the event loop is still running; otherwise Playwright's
        # driver subprocess is torn down at interpreter exit ("unclosed transport" on Windows).
        try:
            yield {}
        finally:
            with contextlib.suppress(Exception):
                await session.close()

    if close_on_disconnect:
        settings["lifespan"] = lifespan
    mcp = FastMCP("browserhitch", **settings)

    def guarded(fn):
        """Wrap a tool so capability/active-profile/profile errors become structured results.

        The wrapper preserves ``fn``'s signature (via functools.wraps + an explicit
        ``__signature__``) so FastMCP still introspects the real tool parameters.
        """

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except UnsupportedCapability as exc:
                return exc.to_error()
            except _NoActiveProfile:
                return {
                    "error": "no_active_profile",
                    "hint": "call use_profile first to select and start a browser profile",
                }
            except ProfileError as exc:
                return {"error": "profile_error", "detail": str(exc)}
            except ValueError as exc:
                return {"error": "invalid_argument", "detail": str(exc)}
            except RuntimeError as exc:
                # e.g. an unreachable chromium_attach CDP endpoint, or a not-yet-started backend.
                return {"error": "backend_error", "detail": str(exc)}

        wrapper.__signature__ = inspect.signature(fn)
        return wrapper

    @mcp.tool()
    @guarded
    async def list_profiles() -> list[dict[str, Any]]:
        """List configured profiles and their (static) capabilities."""
        config = session.config()
        return [
            {
                "name": name,
                "backend": p.backend.value,
                "engine": p.engine,
                "default": name == config.default_profile,
                "capabilities": capabilities_as_dict(capabilities_for_profile(p)),
            }
            for name, p in config.profiles.items()
        ]

    @mcp.tool()
    @guarded
    async def use_profile(name: str | None = None, require: list[str] | None = None) -> dict:
        """Select and start a profile; `require` asserts capabilities (e.g. real_session)."""
        return await session.open(name, require)

    @mcp.tool()
    @guarded
    async def capabilities() -> dict:
        """Report the active backend's capabilities."""
        return capabilities_as_dict(session.require_backend().capabilities())

    @mcp.tool()
    @guarded
    async def goto(url: str) -> dict:
        """Navigate the active tab to a URL."""
        return _page_info_dict(await session.require_backend().goto(url))

    @mcp.tool()
    @guarded
    async def back() -> dict:
        """Go back in history."""
        return _page_info_dict(await session.require_backend().back())

    @mcp.tool()
    @guarded
    async def forward() -> dict:
        """Go forward in history."""
        return _page_info_dict(await session.require_backend().forward())

    @mcp.tool()
    @guarded
    async def reload() -> dict:
        """Reload the active tab."""
        return _page_info_dict(await session.require_backend().reload())

    @mcp.tool()
    @guarded
    async def page_info() -> dict:
        """Current url, title, and ready state."""
        return _page_info_dict(await session.require_backend().page_info())

    @mcp.tool()
    @guarded
    async def snapshot() -> dict:
        """Accessibility snapshot with stable refs (act on these refs, never raw CSS)."""
        return _snapshot_dict(await session.require_backend().snapshot())

    @mcp.tool()
    @guarded
    async def find(query: str) -> dict:
        """Find elements by name, text or value anywhere on the page, including parts a long
        snapshot left out. Returns matching lines with refs you can act on."""
        return _find_dict(await session.require_backend().snapshot(), query)

    @mcp.tool()
    @guarded
    async def read_text() -> str:
        """Visible text of the current page."""
        return await session.require_backend().read_text()

    @mcp.tool(name="click")
    @guarded
    async def click(ref: str) -> dict:
        """Click the element with the given snapshot ref."""
        await session.require_backend().click(ref)
        return {"ok": True}

    @mcp.tool(name="type")
    @guarded
    async def type_(ref: str, text: str) -> dict:
        """Type text into the element with the given ref (appends keystrokes)."""
        await session.require_backend().type(ref, text)
        return {"ok": True}

    @mcp.tool(name="fill")
    @guarded
    async def fill(ref: str, text: str) -> dict:
        """Fill the element with the given ref (clears then sets the value)."""
        await session.require_backend().fill(ref, text)
        return {"ok": True}

    @mcp.tool(name="press")
    @guarded
    async def press(keys: str) -> dict:
        """Press a key or chord (e.g. 'Enter', 'Control+A') on the focused element."""
        await session.require_backend().press(keys)
        return {"ok": True}

    @mcp.tool(name="select")
    @guarded
    async def select(ref: str, value: str) -> dict:
        """Select an option value in the combobox/select with the given ref."""
        await session.require_backend().select(ref, value)
        return {"ok": True}

    @mcp.tool()
    @guarded
    async def tabs() -> list[dict]:
        """List open tabs."""
        return [_tab_dict(t) for t in await session.require_backend().tabs()]

    @mcp.tool()
    @guarded
    async def new_tab(url: str | None = None) -> dict:
        """Open a new tab, optionally navigating it to a URL."""
        return _tab_dict(await session.require_backend().new_tab(url))

    @mcp.tool()
    @guarded
    async def switch_tab(tab_id: str) -> dict:
        """Make the given tab active."""
        await session.require_backend().switch_tab(tab_id)
        return {"ok": True}

    @mcp.tool()
    @guarded
    async def close_tab(tab_id: str) -> dict:
        """Close the given tab."""
        await session.require_backend().close_tab(tab_id)
        return {"ok": True}

    @mcp.tool(name="eval_js")
    @guarded
    async def eval_js(script: str) -> Any:
        """Evaluate a JS function-expression (e.g. '() => document.title') in page context.

        An escape hatch; may return unsupported_capability where js_eval is disabled.
        """
        return await session.require_backend().eval_js(script)

    @mcp.tool()
    @guarded
    async def screenshot(ref: str | None = None, annotated: bool = False) -> dict:
        """PNG screenshot as base64. ref=None for full page; annotated overlays refs (chromium)."""
        import base64

        png = await session.require_backend().screenshot(ref, annotated)
        return {"mime": "image/png", "base64": base64.b64encode(png).decode("ascii")}

    return mcp


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="browserhitch-mcp")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve over streamable HTTP (one long-lived browser session shared by reconnecting "
        "clients) instead of stdio",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default: local)")
    parser.add_argument("--port", type=int, default=8931, help="HTTP port (default: 8931)")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except ProfileError as exc:
        print(f"browserhitch-mcp: {exc}", file=sys.stderr)
        return 2

    # Preflight runs before the event loop starts (it uses Playwright's sync API).
    from browserhitch.preflight import format_report, preflight

    report = preflight(config)
    if report:
        print(format_report(report), file=sys.stderr)

    if sys.platform == "win32":
        # Must happen before the stdio transport starts its blocking stdin reader thread: on
        # Windows, importing numpy (pulled in by `import camoucat`) while that thread has a
        # synchronous read pending on the stdin pipe was observed to deadlock in the DLL load.
        from browserhitch.backends.stealth import preload_engines

        preload_engines(
            p.engine for p in config.profiles.values() if p.backend is BackendType.STEALTH
        )

    if args.http:
        print(f"browserhitch-mcp: serving http://{args.host}:{args.port}/mcp", file=sys.stderr)
        build_server(close_on_disconnect=False, host=args.host, port=args.port).run(
            transport="streamable-http"
        )
    else:
        build_server().run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
