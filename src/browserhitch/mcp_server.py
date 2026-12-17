"""The ``browserhitch-mcp`` entry point — an MCP server over stdio.

Exposes the same operations as the CLI as MCP tools, against one active backend session. The
agent's loop is: ``use_profile`` → ``snapshot`` → act on refs → re-``snapshot``. Honesty is
enforced here: ``use_profile(require=[...])`` and any unsupported operation return the structured
``unsupported_capability`` error instead of silently doing something else.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import os
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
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
_WAIT_FOR_MAX_S = 30.0
_SCROLL_UNTIL_MAX = 200


def _ok(backend: Backend) -> dict[str, Any]:
    """An action's result, plus any alert/confirm/prompt the action triggered."""
    dialogs = backend.pop_dialogs()
    return {"ok": True, "dialogs": dialogs} if dialogs else {"ok": True}


def vet_upload_paths(paths: list[str], upload_dirs: tuple[str, ...]) -> list[str]:
    """Resolve upload paths and require each to be an existing file inside an allowed folder."""
    if not upload_dirs:
        raise ValueError(
            "uploads are off: list the folders the agent may upload from in "
            'browserhitch.toml, e.g. [defaults] upload_dirs = ["~/Downloads/agent-uploads"]'
        )
    roots = [Path(d).expanduser().resolve() for d in upload_dirs]
    out = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not any(path == r or r in path.parents for r in roots):
            allowed = ", ".join(upload_dirs)
            raise ValueError(f"{raw!r} is outside the allowed upload folders ({allowed})")
        if not path.is_file():
            raise ValueError(f"{raw!r} is not an existing file")
        out.append(str(path))
    return out


async def scroll_until_text(
    backend: Backend,
    text: str,
    ref: str | None = None,
    direction: str = "down",
    max_scrolls: int = 40,
    amount: float = 1.0,
) -> dict[str, Any]:
    """Scroll (the page, or the box around ``ref``) until ``text`` is on the page or the end.

    For infinite scroll and virtualized lists, where a model tends to give up after a few
    scrolls. Later scrolls reuse the box the first one picked, so a ref to a row that gets
    re-rendered still works.
    """
    max_scrolls = max(1, min(int(max_scrolls), _SCROLL_UNTIL_MAX))
    scrolls = 0
    last: dict[str, Any] = {}
    while True:
        hits = _find_dict(await backend.snapshot(), text, match_roles=False)
        if hits["matches"]:
            return {
                "found": True,
                "scrolls": scrolls,
                **{k: hits[k] for k in ("matches", "text", "truncated")},
            }
        if scrolls >= max_scrolls:
            return {"found": False, "scrolls": scrolls, "reason": "max_scrolls reached"}
        last = await backend.scroll(
            ref if scrolls == 0 else None, direction, amount, sticky=scrolls > 0
        )
        scrolls += 1
        if last.get("at_end") and not last.get("scrolled_px") and not last.get("new_elements"):
            return {"found": False, "scrolls": scrolls, "reason": "reached the end"}


async def wait_for_text(
    backend: Backend, text: str | None = None, timeout_s: float = 20.0
) -> dict[str, Any]:
    """Re-snapshot until an element's name/value contains ``text`` or the timeout passes.

    Without ``text``, waits for whatever appears next: new elements (by role and name) that were
    not in the first snapshot. That covers "click, then wait for the result" when the agent can't
    know the result's wording. Uses the snapshot, so it sees open shadow roots and frames too.
    """
    timeout_s = max(0.5, min(float(timeout_s), _WAIT_FOR_MAX_S))
    if not (text or "").strip():
        return await _wait_for_new_content(backend, timeout_s)
    needle = text.strip().lower()
    start = time.monotonic()
    hits: dict[str, Any] = {"matches": 0, "text": "", "truncated": False}
    in_page_text = False
    while True:
        try:
            # Names and values only: a role word like "button" must not count as the text.
            hits = _find_dict(await backend.snapshot(), text, match_roles=False)
            # Text past an element's 200-character name is only in the page text.
            in_page_text = not hits["matches"] and needle in (await backend.read_text()).lower()
        except Exception:  # noqa: BLE001 - e.g. the page is mid-navigation; try again
            hits, in_page_text = {"matches": 0, "text": "", "truncated": False}, False
        found = bool(hits["matches"]) or in_page_text
        if found or time.monotonic() - start >= timeout_s:
            out = {
                "found": found,
                "waited_s": round(time.monotonic() - start, 1),
                **{k: hits[k] for k in ("matches", "text", "truncated")},
            }
            if in_page_text:
                out["note"] = "found in the page text; use find() or snapshot() for a ref"
            return out
        await asyncio.sleep(0.5)


async def _wait_for_new_content(backend: Backend, timeout_s: float) -> dict[str, Any]:
    from browserhitch.snapshot import render_nodes_text

    def keys(snap: Snapshot) -> set[tuple[str, str]]:
        return {(n.role, n.name) for n in snap.nodes}

    start = time.monotonic()
    seen: set[tuple[str, str]] | None = None
    while True:
        try:
            snap = await backend.snapshot()
            if seen is None:
                seen = keys(snap)
            else:
                new = [n for n in snap.nodes if (n.role, n.name) not in seen and n.name]
                if new:
                    shown = tuple(replace(n, depth=0) for n in new[:_FIND_LIMIT])
                    return {
                        "found": True,
                        "waited_s": round(time.monotonic() - start, 1),
                        "matches": len(new),
                        "text": render_nodes_text(shown),
                        "truncated": len(new) > _FIND_LIMIT,
                        "note": "new content since the wait began",
                    }
        except Exception:  # noqa: BLE001 - e.g. the page is mid-navigation; try again
            pass
        if time.monotonic() - start >= timeout_s:
            return {
                "found": False,
                "waited_s": round(time.monotonic() - start, 1),
                "matches": 0,
                "text": "",
                "truncated": False,
            }
        await asyncio.sleep(0.5)


def _find_dict(snap: Snapshot, query: str, match_roles: bool = True) -> dict[str, Any]:
    """Elements whose name, value or role contains ``query`` (case-insensitive)."""
    from browserhitch.snapshot import render_nodes_text

    q = query.strip().lower()
    hits = [
        n
        for n in snap.nodes
        if q
        and (q in n.name.lower() or q in (n.value or "").lower() or (match_roles and q == n.role))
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
        backend = session.require_backend()
        await backend.click(ref)
        return _ok(backend)

    @mcp.tool(name="type")
    @guarded
    async def type_(ref: str, text: str) -> dict:
        """Type text into the element with the given ref (appends keystrokes)."""
        backend = session.require_backend()
        await backend.type(ref, text)
        return _ok(backend)

    @mcp.tool(name="fill")
    @guarded
    async def fill(ref: str, text: str) -> dict:
        """Fill the element with the given ref (clears then sets the value)."""
        backend = session.require_backend()
        await backend.fill(ref, text)
        return _ok(backend)

    @mcp.tool(name="press")
    @guarded
    async def press(keys: str) -> dict:
        """Press a key or chord (e.g. 'Enter', 'Control+A') on the focused element."""
        backend = session.require_backend()
        await backend.press(keys)
        return _ok(backend)

    @mcp.tool(name="select")
    @guarded
    async def select(ref: str, value: str) -> dict:
        """Select an option value in the combobox/select with the given ref."""
        backend = session.require_backend()
        await backend.select(ref, value)
        return _ok(backend)

    @mcp.tool()
    @guarded
    async def hover(ref: str) -> dict:
        """Move the pointer over an element, revealing hover-only menus, captions or tooltips.
        Snapshot again afterwards to see what appeared."""
        backend = session.require_backend()
        await backend.hover(ref)
        return _ok(backend)

    @mcp.tool()
    @guarded
    async def scroll(ref: str | None = None, direction: str = "down", amount: float = 1.0) -> dict:
        """Scroll down or up by `amount` screens. With a ref, scrolls the scrollable box that
        contains that element (e.g. a list or chat pane); without one, scrolls the page. Use it to
        load lazy or infinite-scroll content, then snapshot again."""
        if direction not in ("down", "up"):
            raise ValueError("direction must be 'down' or 'up'")
        return await session.require_backend().scroll(ref, direction, amount)

    @mcp.tool()
    @guarded
    async def wait_for(text: str | None = None, timeout_s: float = 20.0) -> dict:
        """Wait for content that loads late (after a click or a request; up to 20 s by default).
        With text, waits until that text appears. Without text, waits for whatever new content
        appears next (use this when you don't know the result's wording). Returns the elements
        with refs, or found=false after the timeout. Like find(), it re-issues refs."""
        return await wait_for_text(session.require_backend(), text, timeout_s)

    @mcp.tool()
    @guarded
    async def scroll_until(
        text: str,
        ref: str | None = None,
        direction: str = "down",
        max_scrolls: int = 40,
        amount: float = 1.0,
    ) -> dict:
        """Keep scrolling (the page, or the list/box containing ref) until text appears or the end
        is reached. Use it for infinite scroll and long or virtualized lists instead of scrolling
        by hand. Returns the matching elements with refs."""
        if direction not in ("down", "up"):
            raise ValueError("direction must be 'down' or 'up'")
        return await scroll_until_text(
            session.require_backend(), text, ref, direction, max_scrolls, amount
        )

    @mcp.tool()
    @guarded
    async def dialogs(action: str | None = None, prompt_text: str | None = None) -> dict:
        """See and control page pop-ups (alert/confirm/prompt). Alerts are always accepted;
        confirms and prompts are dismissed unless you set action='accept' (with prompt_text for a
        prompt) BEFORE the step that opens them. Returns the policy and recent dialogs."""
        backend = session.require_backend()
        if action is not None:
            backend.set_dialog_policy(action, prompt_text)
        policy, text = backend._dialog_policy
        return {"policy": policy, "prompt_text": text, "recent": backend.pop_dialogs()}

    @mcp.tool()
    @guarded
    async def upload(ref: str, paths: list[str]) -> dict:
        """Attach files to a file input (<input type=file>) by ref. Only files inside the folders
        configured as upload_dirs are allowed."""
        backend = session.require_backend()
        await backend.upload(ref, vet_upload_paths(paths, session.config().upload_dirs))
        return _ok(backend)

    @mcp.tool()
    @guarded
    async def ask_human(message: str, timeout_s: float = 300.0) -> dict:
        """Hand control to the person at the browser for a step only they should do (log in,
        2FA, a captcha, a payment). Shows a banner with your message in the visible browser and
        waits until they click Done (or the timeout). Not available for headless sessions."""
        timeout_s = max(5.0, min(float(timeout_s), 1800.0))
        return await session.require_backend().handoff(message, timeout_s)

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


class BearerTokenMiddleware:
    """ASGI wrapper that rejects HTTP requests without ``Authorization: Bearer <token>``.

    Over HTTP any local program could otherwise drive the browser, including a real, logged-in
    session. The token is compared in constant time.
    """

    def __init__(self, app: Any, token: str) -> None:
        self._app = app
        self._token = token.encode()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            import hmac

            header = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(header, b"Bearer " + self._token):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b'{"error": "unauthorized: bearer token required"}',
                    }
                )
                return
        await self._app(scope, receive, send)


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
    parser.add_argument(
        "--token",
        help="HTTP: require 'Authorization: Bearer <token>' (or set BROWSERHITCH_TOKEN)",
    )
    parser.add_argument("--token-file", help="HTTP: read the bearer token from this file")
    args = parser.parse_args(argv)

    token = args.token or os.environ.get("BROWSERHITCH_TOKEN")
    if args.token_file:
        token = Path(args.token_file).expanduser().read_text("utf-8").strip()
    asked = args.token is not None or args.token_file or "BROWSERHITCH_TOKEN" in os.environ
    if args.http and asked and not token:
        # A token was asked for: an empty one must not quietly mean "no auth".
        print(
            "browserhitch-mcp: the token is empty; refusing to serve without auth", file=sys.stderr
        )
        return 2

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
        server = build_server(close_on_disconnect=False, host=args.host, port=args.port)
        auth = "bearer token required" if token else "no token (any local program can connect)"
        print(
            f"browserhitch-mcp: serving http://{args.host}:{args.port}/mcp ({auth})",
            file=sys.stderr,
        )
        if token:
            import uvicorn

            app = BearerTokenMiddleware(server.streamable_http_app(), token)
            uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        else:
            server.run(transport="streamable-http")
    else:
        build_server().run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
