"""``ExtensionAttachBackend`` — act as the user in their real Firefox / Zen, through an extension.

Firefox-family browsers have no Chrome DevTools Protocol to attach to, and starting them in
automation mode is detectable and needs a restart. Instead the *browserhitch bridge* extension
(``extension/firefox``) runs inside the user's own browser and connects to this backend over a
local WebSocket (``127.0.0.1``, pairing token). Pages see the user's real cookies and logins.

* The agent works only in tabs it opened (plus popups those tabs open); the user's tabs are
  never read or driven.
* Page work runs as content scripts (``tabs.executeScript``), which page CSP can't block; input is
  synthetic (``isTrusted`` false), as with Safari. ``eval_js`` reaches page globals through
  ``wrappedJSObject`` and falls back to the content world if the page's CSP forbids eval.
* Dialogs are replaced in agent tabs by a non-blocking shim (``exportFunction``), installed as
  each page starts loading; a dialog a page opens in its very first script can still beat it.
* Pairing is mutual: both sides prove they know the token (HMAC over each other's challenge), the
  token never crosses the socket, and the extension runs nothing until this side has proven
  itself. Connections from web pages (an ``http(s)`` Origin) are refused outright.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import mimetypes
import os
import secrets
import time
from pathlib import Path
from typing import Any

from browserhitch.backends.base import Backend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.dom_js import (
    DEEP_FIND_JS,
    SCROLL_JS,
    SYNTH_CLICK_JS,
    SYNTH_HOVER_JS,
    SYNTH_KEYS,
    SYNTH_PRESS_JS,
    SYNTH_SELECT_JS,
    SYNTH_TYPE_JS,
)
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.snapshot import SNAPSHOT_JS, build_snapshot, normalize_ref

DEFAULT_PORT = 8932
TOKEN_FILE = Path("~/.config/browserhitch/extension-token").expanduser()

# Content-world dialog shim: the page's alert/confirm/prompt are replaced (exportFunction) with
# versions that log into the content world and answer from its policy.
_EXT_DIALOG_SHIM_JS = r"""
(() => {
  if (window.__bhDialogShim) return true;
  window.__bhDialogShim = true;
  window.__bhDialogs = window.__bhDialogs || [];
  if (!window.__bhPolicy) window.__bhPolicy = ['dismiss', null];
  const page = window.wrappedJSObject;
  const log = (type, message, handled) => {
    window.__bhDialogs.push({type, message: String(message ?? '').slice(0, 500), handled});
  };
  exportFunction((m) => { log('alert', m, 'accepted'); }, page, {defineAs: 'alert'});
  exportFunction((m) => {
    const ok = window.__bhPolicy[0] === 'accept';
    log('confirm', m, ok ? 'accepted' : 'dismissed');
    return ok;
  }, page, {defineAs: 'confirm'});
  exportFunction((m, def) => {
    const ok = window.__bhPolicy[0] === 'accept';
    log('prompt', m, ok ? 'accepted' : 'dismissed');
    return ok ? (window.__bhPolicy[1] ?? def ?? '') : null;
  }, page, {defineAs: 'prompt'});
  return true;
})()
"""

# Mutation counter for settling (content world; persists across executeScript calls).
_COUNTER_JS = r"""
(() => {
  if (!window.__bhMutObs) {
    window.__bhMut = 0;
    window.__bhMutObs = new MutationObserver(() => { window.__bhMut += 1; });
    window.__bhMutObs.observe(document.documentElement,
      {childList: true, subtree: true, characterData: true});
  }
  return [window.__bhMut, document.readyState];
})()
"""


def load_or_create_token(profile: Profile) -> str:
    """The pairing token: from the profile, or one kept in TOKEN_FILE (created owner-only)."""
    if profile.extra.get("token"):
        return str(profile.extra["token"])
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text("utf-8").strip()
        if token:
            return token  # an empty file is never a valid token: fall through and regenerate
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    return token


def _mac(token: str, text: str) -> str:
    return hmac.new(token.encode(), text.encode(), hashlib.sha256).hexdigest()


class ExtensionAttachBackend(Backend):
    """The user's real Firefox/Zen session, through the browserhitch bridge extension."""

    name = "extension_attach"

    def __init__(self, snapshot_max_chars: int = 8000) -> None:
        self._snapshot_max_chars = snapshot_max_chars
        self._profile: Profile | None = None
        self._server: Any = None
        self._conn: Any = None
        self._connected = asyncio.Event()
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._token = ""
        self._tabs: dict[str, int] = {}  # our tab id -> browser tab id
        self._active_id: str | None = None
        self._counter = 0
        self._browser_name = ""

    # ------------------------------------------------------------------ lifecycle
    async def start(self, profile: Profile) -> None:
        from websockets.asyncio.server import serve

        self._profile = profile
        self._token = load_or_create_token(profile)
        port = int(profile.extra.get("port", DEFAULT_PORT))
        # Screenshots and big pages are large messages; the default 1 MiB limit would drop them.
        self._server = await serve(self._handle, "127.0.0.1", port, max_size=64 * 2**20)
        wait_s = float(profile.extra.get("connect_timeout", 20))
        try:
            await asyncio.wait_for(self._connected.wait(), wait_s)
        except TimeoutError:
            await self.stop()
            where = "its token" if profile.extra.get("token") else f"the token in {TOKEN_FILE}"
            raise RuntimeError(
                f"the browserhitch bridge extension didn't connect on 127.0.0.1:{port} within "
                f"{wait_s:.0f}s. Install it in your Firefox/Zen (extension/firefox), open its "
                f"settings and paste {where}, with port {port}."
            ) from None
        hello = await self._call("hello", dialogShim=_EXT_DIALOG_SHIM_JS)
        self._browser_name = hello.get("browser", "")
        await self._open_tab("about:blank", activate=True)

    async def stop(self) -> None:
        try:
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
        finally:
            self._server = None
            self._conn = None
            self._connected.clear()
            for fut in self._pending.values():
                if not fut.done():
                    fut.cancel()
            self._pending.clear()
            self._tabs.clear()
            self._active_id = None

    async def _handle(self, conn: Any) -> None:
        """One extension connection: mutual token proof, then route replies to waiting calls."""
        origin = conn.request.headers.get("Origin", "")
        if origin.startswith(("http:", "https:", "file:")):
            await conn.close(code=4403, reason="web pages may not connect")
            return
        server_nonce = secrets.token_hex(16)
        try:
            await conn.send(json.dumps({"type": "challenge", "nonce": server_nonce}))
            auth = json.loads(await asyncio.wait_for(conn.recv(), 10))
            ext_nonce = str(auth.get("nonce", ""))
            expected = _mac(self._token, f"ext:{server_nonce}:{ext_nonce}")
            if not (ext_nonce and hmac.compare_digest(expected, str(auth.get("mac", "")))):
                await conn.close(code=4401, reason="bad token")
                return
            await conn.send(
                json.dumps(
                    {"type": "auth_ok", "mac": _mac(self._token, f"srv:{ext_nonce}:{server_nonce}")}
                )
            )
        except Exception:  # noqa: BLE001 - malformed or silent peer
            await conn.close(code=4401, reason="authentication failed")
            return
        self._conn = conn
        self._connected.set()
        try:
            async for raw in conn:
                msg = json.loads(raw)
                fut = self._pending.pop(msg.get("id"), None)
                if fut is not None and not fut.done():
                    if msg.get("ok"):
                        fut.set_result(msg.get("result"))
                    else:
                        fut.set_exception(RuntimeError(msg.get("error") or "extension error"))
        finally:
            if self._conn is conn:
                self._conn = None
                self._connected.clear()
                for fut in self._pending.values():  # fail waiting calls now, not after a timeout
                    if not fut.done():
                        fut.set_exception(RuntimeError("the bridge extension disconnected"))

    async def _call(self, op: str, timeout: float = 45.0, **params: Any) -> Any:
        if self._conn is None:
            raise RuntimeError("the browserhitch bridge extension is not connected")
        msg_id = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        await self._conn.send(json.dumps({"id": msg_id, "op": op, **params}))
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(msg_id, None)

    # --------------------------------------------------------------- tab plumbing
    async def _open_tab(self, url: str, *, activate: bool) -> str:
        result = await self._call("openTab", url=url, active=activate)
        self._counter += 1
        tab_id = f"t{self._counter}"
        self._tabs[tab_id] = result["tabId"]
        if activate or self._active_id is None:
            self._active_id = tab_id
        return tab_id

    def _browser_tab(self) -> int:
        if self._active_id is None or self._active_id not in self._tabs:
            raise RuntimeError("no active page; call start(profile) first")
        return self._tabs[self._active_id]

    async def _exec(self, code: str, tab: int | None = None) -> Any:
        return await self._call(
            "exec", tabId=tab if tab is not None else self._browser_tab(), code=code
        )

    async def _settle(self, max_s: float = 2.5) -> None:
        """Wait until any navigation the action started has finished and the DOM is quiet.

        A click on a link starts its navigation a moment later, so wait briefly, then keep
        waiting (up to 20 s) while the extension reports a top-level navigation in flight.
        """
        await asyncio.sleep(0.15)
        deadline = time.monotonic() + max_s
        nav_deadline = time.monotonic() + 20
        last, stable_since = None, time.monotonic()
        while time.monotonic() < deadline:
            try:
                navigating = await self._call("navState", tabId=self._browser_tab())
            except Exception:  # noqa: BLE001
                navigating = False
            if navigating and time.monotonic() < nav_deadline:
                deadline = max(deadline, time.monotonic() + 0.5)
                stable_since = time.monotonic()
                await asyncio.sleep(0.1)
                continue
            try:
                count, ready = await self._exec(_COUNTER_JS)
            except Exception:  # noqa: BLE001 - navigating
                count, ready = None, "loading"
            if count != last or ready == "loading":
                last, stable_since = count, time.monotonic()
            elif time.monotonic() - stable_since >= 0.3:
                break
            await asyncio.sleep(0.1)
        try:
            dialogs = await self._exec("(window.__bhDialogs || []).splice(0)")
        except Exception:  # noqa: BLE001
            dialogs = []
        for d in dialogs or []:
            self._log_dialog(d["type"], d["message"], d["handled"])

    async def _before_action(self) -> None:
        action, text = self._dialog_policy
        if getattr(self, "_sent_policy", None) != self._dialog_policy:
            # The extension applies it to pages the action loads, too.
            await self._call("policy", policy=[action, text])
            self._sent_policy = self._dialog_policy
        await self._exec(
            # lastgate-ignore-next-line: builds page JavaScript, not a secret
            f"{_EXT_DIALOG_SHIM_JS}; window.__bhPolicy = {json.dumps([action, text])}; true"
        )

    async def _el(self, fn_js: str, ref: str, *args: Any) -> Any:
        arg_js = ", ".join(json.dumps(a) for a in args)
        found = f"({DEEP_FIND_JS.strip()})({json.dumps(normalize_ref(ref))})"
        result = await self._exec(
            f"(() => {{ const el = {found}; if (!el) return '__stale__';"
            f" return ({fn_js})(el{', ' + arg_js if arg_js else ''}); }})()"
        )
        if result == "__stale__":
            raise ValueError(
                f"ref {ref!r} is not on the current page; call snapshot() first "
                f"(refs are assigned by snapshot and become stale after navigation)"
            )
        return result

    # ----------------------------------------------------------------- navigation
    async def goto(self, url: str) -> PageInfo:
        await self._call("navigate", tabId=self._browser_tab(), url=url)
        await self._settle(4.0)
        return await self.page_info()

    async def _history(self, direction: str) -> PageInfo:
        await self._call("history", tabId=self._browser_tab(), direction=direction)
        await self._settle()
        return await self.page_info()

    async def back(self) -> PageInfo:
        return await self._history("back")

    async def forward(self) -> PageInfo:
        return await self._history("forward")

    async def reload(self) -> PageInfo:
        return await self._history("reload")

    # ----------------------------------------------------------------- observation
    async def snapshot(self) -> Snapshot:
        raw = await self._exec(f"({SNAPSHOT_JS})()")
        info = await self.page_info()
        return build_snapshot(info.url, info.title, raw or [], self._snapshot_max_chars)

    async def read_text(self) -> str:
        return await self._exec("document.body ? document.body.innerText : ''") or ""

    async def page_info(self) -> PageInfo:
        url, title, ready = await self._exec("[location.href, document.title, document.readyState]")
        return PageInfo(url=url, title=title, ready_state=str(ready))

    # ----------------------------------------------------------------- interaction
    async def click(self, ref: str) -> None:
        await self._before_action()
        await self._el(SYNTH_CLICK_JS, ref)
        await self._settle()

    async def type(self, ref: str, text: str) -> None:
        await self._before_action()
        await self._el(SYNTH_TYPE_JS, ref, text, False)
        await self._settle()

    async def fill(self, ref: str, text: str) -> None:
        await self._before_action()
        await self._el(SYNTH_TYPE_JS, ref, text, True)
        await self._settle()

    async def press(self, keys: str) -> None:
        await self._before_action()
        key = keys.split("+")[-1]
        await self._exec(f"({SYNTH_PRESS_JS})({json.dumps(SYNTH_KEYS.get(key, key))})")
        await self._settle()

    async def select(self, ref: str, value: str) -> None:
        await self._before_action()
        await self._el(SYNTH_SELECT_JS, ref, value)
        await self._settle()

    async def hover(self, ref: str) -> None:
        await self._before_action()
        await self._el(SYNTH_HOVER_JS, ref)
        await self._settle()

    async def scroll(
        self,
        ref: str | None = None,
        direction: str = "down",
        amount: float = 1.0,
        sticky: bool = False,
    ) -> dict[str, Any]:
        arg = {
            "id": normalize_ref(ref) if ref else None,
            "direction": direction,
            "amount": amount,
            "sticky": sticky,
        }
        count = "document.getElementsByTagName('*').length"
        before = await self._exec(count)
        result = await self._exec(f"({SCROLL_JS})({json.dumps(arg)})")
        if isinstance(result, dict) and result.get("error") == "stale_ref":
            raise ValueError(f"ref {ref!r} is not on the current page; call snapshot() first")
        await self._settle()
        result["new_elements"] = max(0, (await self._exec(count)) - before)
        return result

    async def upload(self, ref: str, paths: list[str]) -> None:
        files = []
        for p in paths:
            data = Path(p).read_bytes()
            files.append(
                {
                    "name": Path(p).name,
                    "type": mimetypes.guess_type(p)[0] or "application/octet-stream",
                    "b64": base64.b64encode(data).decode(),
                }
            )
        set_files = r"""
(el, files) => {
  if (!(el instanceof HTMLInputElement) || el.type !== 'file') throw new Error('not a file input');
  const dt = new DataTransfer();
  for (const f of files) {
    const bytes = Uint8Array.from(atob(f.b64), (c) => c.charCodeAt(0));
    dt.items.add(new File([bytes], f.name, {type: f.type}));
  }
  el.files = dt.files;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}
"""
        await self._el(set_files, ref, files)
        await self._settle()

    # ------------------------------------------------------- escape hatches / optional
    async def eval_js(self, script: str) -> Any:
        self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
        # Page world first (sees page globals); the page's CSP may forbid eval there, in which
        # case evaluate in the content world (DOM access, no page globals).
        # JSON-safe result: a Window/Node can't be serialized, so it comes back as its string form.
        code = (
            "(async () => { let v = (" + script + "); if (typeof v === 'function') v = v();"
            " v = await v; if (v === undefined || v === null) return null;"
            " try { return JSON.stringify(v); }"
            " catch (e) { return JSON.stringify(String(v)); } })()"
        )
        # Only a synchronous eval failure (CSP) falls back; the script's own rejection must not
        # run it a second time in the content world.
        page_code = (
            "(async () => { const src = " + json.dumps(code) + "; let p;"
            " try { p = window.wrappedJSObject.eval(src); }"
            " catch (e) { return {fallback: String(e)}; }"
            " return {ok: await p}; })()"
        )
        result = await self._exec(page_code)
        text = (
            result["ok"] if isinstance(result, dict) and "ok" in result else await self._exec(code)
        )
        return json.loads(text) if isinstance(text, str) else text

    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        self._require(
            not annotated,
            "annotated_screenshots",
            "use a chromium engine for annotated screenshots",
        )
        data = await self._call("screenshot", tabId=self._browser_tab())
        return base64.b64decode(data)

    # ----------------------------------------------------------------------- tabs
    async def tabs(self) -> list[TabInfo]:
        live = {t["tabId"]: t for t in await self._call("listTabs")}
        known = set(self._tabs.values())
        for browser_id in live:
            if browser_id not in known:  # a popup our tab opened
                self._counter += 1
                self._tabs[f"t{self._counter}"] = browser_id
        for tab_id, browser_id in list(self._tabs.items()):
            if browser_id not in live:
                del self._tabs[tab_id]
        if self._active_id not in self._tabs:
            self._active_id = next(iter(self._tabs), None)
        return [
            TabInfo(
                tab_id=tab_id,
                url=live[b]["url"],
                title=live[b]["title"],
                active=tab_id == self._active_id,
            )
            for tab_id, b in self._tabs.items()
        ]

    async def new_tab(self, url: str | None = None) -> TabInfo:
        tab_id = await self._open_tab(url or "about:blank", activate=True)
        await self._settle()
        info = await self.page_info()
        return TabInfo(tab_id=tab_id, url=info.url, title=info.title, active=True)

    async def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        self._active_id = tab_id
        await self._call("activate", tabId=self._tabs[tab_id])

    async def close_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        await self._call("closeTab", tabId=self._tabs.pop(tab_id))
        if self._active_id == tab_id:
            self._active_id = next(iter(self._tabs), None)

    # ------------------------------------------------------------------ introspection
    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(name="<unstarted>", backend=BackendType.EXTENSION_ATTACH)
        return capabilities_for_profile(profile)
