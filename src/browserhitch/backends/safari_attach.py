"""``SafariAttachBackend`` — act as the user in their real, running Safari (macOS).

safaridriver (the ``safari`` backend) always starts a fresh automation session. This backend
instead drives the user's own Safari through AppleScript's ``do JavaScript``, so pages see the
user's real cookies and logins. Requirements on the Mac:

* Safari ▸ Settings ▸ Advanced ▸ "Show features for web developers", then Settings ▸ Developer ▸
  "Allow JavaScript from Apple Events" (asks for the Mac password once);
* the process sending Apple Events (Terminal, or ``sshd`` for remote use) allowed to control
  Safari (macOS asks the first time).

It can run on the Mac itself, or from another machine over SSH (profile ``ssh_host``), keeping one
SSH connection open to a tiny helper that runs ``osascript`` per request.

Everything happens through page JavaScript, so input is synthetic (``isTrusted`` is false) and
CSS ``:hover`` styles don't apply. File uploads are impossible from page script and are refused.
The agent works in a Safari window of its own and never touches the user's other windows. Tabs in
that window are tracked by position and checked by URL before every step; if they moved (a popup
opened beside its opener, a tab was closed or dragged), the window is re-mapped first. A tab the
user drags *into* the agent's window becomes the agent's. Dialogs are replaced once a page has
loaded; one a page opens while still loading blocks Safari until someone answers it. While a
session is open, ``caffeinate`` keeps the Mac awake.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import shutil
import sys
import time
from collections import Counter
from typing import Any

from browserhitch.backends.base import Backend
from browserhitch.capabilities import Capabilities, capabilities_for_profile
from browserhitch.dom_js import (
    DEEP_FIND_JS,
    SCROLL_JS,
)
from browserhitch.dom_js import (
    SYNTH_CLICK_JS as _CLICK_JS,
)
from browserhitch.dom_js import (
    SYNTH_HOVER_JS as _HOVER_JS,
)
from browserhitch.dom_js import (
    SYNTH_KEYS as _KEYS,
)
from browserhitch.dom_js import (
    SYNTH_PRESS_JS as _PRESS_JS,
)
from browserhitch.dom_js import (
    SYNTH_SELECT_JS as _SELECT_JS,
)
from browserhitch.dom_js import (
    SYNTH_TYPE_JS as _TYPE_JS,
)
from browserhitch.models import BackendType, PageInfo, Profile, Snapshot, TabInfo
from browserhitch.snapshot import SNAPSHOT_JS, build_snapshot, normalize_ref

_ENABLE_HINT = (
    "in Safari turn on Settings > Advanced > 'Show features for web developers', then "
    "Settings > Developer > 'Allow JavaScript from Apple Events'"
)

# Runs on the Mac for SSH sessions: one JSON request per line in, one JSON reply per line out,
# each reply carrying its request's id. It keeps the Mac awake for exactly as long as it runs
# (it exits when the SSH connection closes its input).
_REMOTE_HELPER = r"""
import base64, json, os, subprocess, sys
try:
    subprocess.Popen(["caffeinate", "-i", "-d", "-w", str(os.getpid())])
except OSError:
    pass
for line in sys.stdin:
    req = json.loads(line)
    try:
        if "shot" in req:  # capture one window by id; the PNG comes back base64-encoded
            path = "/tmp/bh-shot-%d.png" % os.getpid()
            p = subprocess.run(["screencapture", "-x", "-o", "-l%d" % req["shot"], "-t", "png",
                                path], capture_output=True, text=True, timeout=req.get("timeout"))
            out = ""
            if p.returncode == 0 and os.path.exists(path):
                with open(path, "rb") as fh:
                    out = base64.b64encode(fh.read()).decode()
            if os.path.exists(path):
                os.remove(path)
            reply = {"out": out, "err": p.stderr, "code": p.returncode}
        else:
            p = subprocess.run(["osascript", "-"], input=req["script"], capture_output=True,
                               text=True, timeout=req.get("timeout"))
            reply = {"out": p.stdout, "err": p.stderr, "code": p.returncode}
    except subprocess.TimeoutExpired:
        reply = {"out": "", "err": "timed out", "code": 124}
    reply["id"] = req.get("id")
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()
"""

_SEP = "\x1e"  # separates a script's result from the tab URL in _tell replies


def _as_string(text: str) -> str:
    """An AppleScript string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class _Osascript:
    """Runs AppleScript locally, or on a remote Mac through one persistent SSH connection."""

    def __init__(self, ssh_host: str | None, ssh_command: str | None) -> None:
        self._host = ssh_host
        self._ssh = ssh_command or _default_ssh()
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._seq = 0

    async def start(self) -> None:
        if not self._host:
            if sys.platform != "darwin":
                raise RuntimeError(
                    "safari_attach runs on macOS, or set ssh_host to drive a Mac over SSH"
                )
            return
        helper = base64.b64encode(_REMOTE_HELPER.encode()).decode()
        remote = f"python3 -u -c \"import base64;exec(base64.b64decode('{helper}'))\""
        self._proc = await asyncio.create_subprocess_exec(
            self._ssh,
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=30",
            self._host,
            remote,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 2**20,  # a screenshot reply is one long base64 line
        )

    async def run(self, script: str, timeout: float = 45.0) -> str:
        try:
            async with self._lock:
                code, out_s, err_s = await self._run_locked(script, timeout)
        except TimeoutError:
            code, out_s, err_s = 124, "", "timed out"
        if code == 124 and err_s == "timed out":
            raise RuntimeError(
                f"Safari didn't answer within {timeout:.0f}s; the page may be showing a dialog "
                "or sheet (ask_human can hand it to the person at the Mac)"
            )
        if code != 0:
            if "Allow JavaScript from Apple Events" in err_s:
                raise RuntimeError(f"Safari refused JavaScript: {_ENABLE_HINT}")
            if "Not authorized to send Apple events" in err_s or "-1743" in err_s:
                raise RuntimeError(
                    "macOS blocked controlling Safari: allow it in System Settings > Privacy & "
                    "Security > Automation (for Terminal, or sshd when used over SSH)"
                )
            raise RuntimeError(f"AppleScript failed: {err_s.strip()[:300]}")
        return out_s.rstrip("\n")

    async def _run_locked(self, script: str, timeout: float) -> tuple[int, str, str]:
        if not self._host:
            proc = await asyncio.create_subprocess_exec(
                "osascript",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(script.encode()), timeout)
            except BaseException:  # timed out or cancelled: don't leave osascript hanging
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                raise
            return proc.returncode or 0, out.decode(), err.decode()
        return await self._request({"script": script}, timeout)

    async def _request(self, request: dict, timeout: float) -> tuple[int, str, str]:
        """Send one request to the remote helper and wait for its reply (lock held)."""
        if self._proc is None or self._proc.returncode is not None:
            raise RuntimeError(f"SSH connection to {self._host} is closed")
        self._seq += 1
        seq = self._seq
        request = {**request, "id": seq, "timeout": timeout}
        self._proc.stdin.write((json.dumps(request) + "\n").encode())
        await self._proc.stdin.drain()
        deadline = time.monotonic() + timeout + 5
        while True:
            line = await asyncio.wait_for(
                self._proc.stdout.readline(), max(0.1, deadline - time.monotonic())
            )
            if not line:
                raise RuntimeError(f"SSH connection to {self._host} closed")
            reply = json.loads(line)
            if reply.get("id") == seq:  # earlier replies belong to abandoned requests
                return reply["code"], reply["out"], reply["err"]

    async def screenshot(self, window_id: int, timeout: float = 30.0) -> bytes:
        """A PNG of one Safari window, by id (captured even if other windows cover it)."""
        if self._host:
            try:
                async with self._lock:
                    code, out, err = await self._request({"shot": window_id}, timeout)
            except TimeoutError:
                code, out, err = 124, "", "timed out"
            data = base64.b64decode(out) if code == 0 and out else b""
            # lastgate-ignore-next-line: a file path, not a secret
            who = "sshd-keygen-wrapper (/usr/libexec/sshd-keygen-wrapper)"
        else:
            tmp = f"/tmp/bh-shot-{os.getpid()}.png"
            proc = await asyncio.create_subprocess_exec(
                "screencapture", "-x", "-o", f"-l{window_id}", "-t", "png", tmp
            )
            await proc.wait()
            try:
                with open(tmp, "rb") as fh:
                    data = fh.read()
            except OSError:
                data = b""
            finally:
                with contextlib.suppress(OSError):
                    os.remove(tmp)
            err = ""
            who = "the app running browserhitch (e.g. Terminal)"
        if not data:
            raise RuntimeError(
                "macOS refused to capture the agent's Safari window: allow Screen Recording for "
                f"{who} in System Settings > Privacy & Security > Screen & System Audio "
                f"Recording ({err.strip()[:120] or 'no image'})"
            )
        return data

    async def caffeinate(self) -> asyncio.subprocess.Process | None:
        """Keep the Mac from idle-sleeping while the session is open (ends with the process).
        Over SSH the remote helper does this itself, tied to its own lifetime."""
        if self._host:
            return None
        try:
            return await asyncio.create_subprocess_exec(
                "caffeinate",
                "-i",
                "-w",
                str(os.getpid()),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return None

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.stdin.close()
            try:
                await asyncio.wait_for(self._proc.wait(), 5)
            except TimeoutError:
                self._proc.kill()
        self._proc = None


def _default_ssh() -> str:
    # On Windows the built-in OpenSSH client uses the Windows ssh-agent (passphrase keys).
    win = r"C:\Windows\System32\OpenSSH\ssh.exe"
    if sys.platform == "win32" and os.path.exists(win):
        return win
    return shutil.which("ssh") or "ssh"


# Installed in the agent's tab after every navigation: a mutation counter for settling, and
# alert/confirm/prompt replacements (a real dialog would block AppleScript until dismissed).
_PAGE_SETUP_JS = r"""
(policy) => {
  if (!window.__bhSetup) {
    window.__bhSetup = true;
    window.__bhMut = 0;
    window.__bhDialogs = [];
    new MutationObserver(() => { window.__bhMut += 1; })
      .observe(document.documentElement, {childList: true, subtree: true, characterData: true});
    const log = (type, message, handled) => {
      window.__bhDialogs.push({type, message: String(message).slice(0, 500), handled});
    };
    window.alert = (m) => { log('alert', m, 'accepted'); };
    window.confirm = (m) => {
      const ok = window.__bhPolicy[0] === 'accept';
      log('confirm', m, ok ? 'accepted' : 'dismissed');
      return ok;
    };
    window.prompt = (m, def) => {
      const ok = window.__bhPolicy[0] === 'accept';
      log('prompt', m, ok ? 'accepted' : 'dismissed');
      return ok ? (window.__bhPolicy[1] ?? def ?? '') : null;
    };
  }
  window.__bhPolicy = policy;
  return [window.__bhMut, document.readyState, location.href];
}
"""


class SafariAttachBackend(Backend):
    """The user's own Safari, driven through AppleScript ``do JavaScript``."""

    name = "safari_attach"

    def __init__(self, snapshot_max_chars: int = 8000) -> None:
        self._snapshot_max_chars = snapshot_max_chars
        self._profile: Profile | None = None
        self._osa: _Osascript | None = None
        self._awake: asyncio.subprocess.Process | None = None
        # The agent works in a Safari window of its own; its tabs are tracked by position.
        # (window.name can't mark a tab: browsers clear it on cross-site navigation.)
        self._window_id: int | None = None
        self._order: list[str] = []  # tab ids in window order (index = position + 1)
        self._urls: dict[str, str | None] = {}  # tab id -> URL Safari last reported for it
        self._active_id: str | None = None
        self._counter = 0

    @property
    def _tabs(self) -> dict[str, int]:
        return {tab_id: i + 1 for i, tab_id in enumerate(self._order)}

    # ------------------------------------------------------------------ lifecycle
    async def start(self, profile: Profile) -> None:
        self._profile = profile
        self._osa = _Osascript(profile.extra.get("ssh_host"), profile.extra.get("ssh_command"))
        await self._osa.start()
        self._awake = await self._osa.caffeinate()
        await self._open_tab("about:blank", activate=True)

    async def stop(self) -> None:
        try:
            if self._osa is not None:
                await self._osa.close()
        finally:
            if self._awake is not None and self._awake.returncode is None:
                self._awake.kill()
            self._awake = None
            self._osa = None
            self._order.clear()
            self._urls.clear()
            self._window_id = None
            self._active_id = None

    # --------------------------------------------------------------- tab plumbing
    async def _open_tab(self, url: str, *, activate: bool) -> str:
        self._counter += 1
        tab_id = f"t{self._counter}"
        if self._window_id is None or not await self._window_exists():
            # A window of its own: the user's windows and tabs are never touched.
            wid = await self._as(f"""
tell application "Safari"
  make new document with properties {{URL:{_as_string(url)}}}
  return (id of window 1) as text
end tell""")
            self._window_id = int(wid)
            self._order = [tab_id]
            self._urls = {tab_id: None}
        else:
            await self._resync()  # adopt popups first, so "end of tabs" is where we expect
            await self._as(f"""
tell application "Safari"
  tell window id {self._window_id}
    set t to make new tab at end of tabs with properties {{URL:{_as_string(url)}}}
    set current tab to t
  end tell
end tell""")
            self._order.append(tab_id)
            self._urls[tab_id] = None
        if activate or self._active_id is None:
            self._active_id = tab_id
        return tab_id

    async def _window_exists(self) -> bool:
        out = await self._as(
            f'tell application "Safari" to return (exists window id {self._window_id}) as text'
        )
        return out.strip() == "true"

    def _marker(self) -> str:
        """The active tab's id (kept for the call sites' naming)."""
        if self._active_id is None or self._active_id not in self._order:
            raise RuntimeError("no active page; call start(profile) first")
        return self._active_id

    async def _tell(self, tab_id: str, body: str, *, keep_url: bool = True) -> str:
        """Run AppleScript ``body`` (which may set ``r``) with ``t`` bound to the agent tab.

        The tab at the remembered position must still show the URL Safari last reported for it;
        otherwise the window is re-mapped and the step retried, so it never lands on a tab that
        moved into that position.
        """
        for attempt in range(2):
            if tab_id not in self._order or self._window_id is None:
                raise RuntimeError(f"the agent tab {tab_id!r} was closed; call tabs()")
            index = self._order.index(tab_id) + 1
            expected = self._urls.get(tab_id)
            check = (
                f'  if ((URL of t) as text) is not {_as_string(expected)} then error "BH_MOVED"\n'
                if expected is not None
                else ""
            )
            tail = " & (character id 30) & ((URL of t) as text)" if keep_url else ""
            try:
                out = await self._as(f"""
tell application "Safari"
  if not (exists window id {self._window_id}) then error "the agent's Safari window was closed"
  set w to window id {self._window_id}
  if (count of tabs of w) < {index} then error "BH_MOVED"
  set t to tab {index} of w
{check}  set r to ""
{body}
  return (r as text){tail}
end tell""")
            except RuntimeError as exc:
                if "BH_MOVED" in str(exc) and attempt == 0:
                    await self._resync()
                    continue
                if "BH_MOVED" in str(exc):
                    raise RuntimeError(
                        f"the agent tab {tab_id!r} moved or was closed; call tabs()"
                    ) from None
                raise
            if not keep_url:
                return out
            result, _, url = out.rpartition(_SEP)
            self._urls[tab_id] = url
            return result
        raise AssertionError("unreachable")

    async def _window_urls(self) -> list[str]:
        out = await self._as(f"""
tell application "Safari"
  set out to ""
  repeat with t in tabs of window id {self._window_id}
    set out to out & ((URL of t) as text) & (character id 30)
  end repeat
  return out
end tell""")
        return out.split(_SEP)[:-1]

    async def _resync(self) -> None:
        """Re-map tab ids to positions in the agent's window by URL: keep tabs that moved, drop
        closed ones, adopt new ones (popups the agent's pages opened)."""
        if self._window_id is None or not await self._window_exists():
            self._order, self._urls, self._active_id = [], {}, None
            return
        urls = await self._window_urls()
        owner: list[str | None] = [None] * len(urls)
        known_counts = Counter(self._urls.get(t) for t in self._order)
        url_counts = Counter(urls)
        leftover = []
        for tab_id in self._order:
            url = self._urls.get(tab_id)
            if url is not None and known_counts[url] == 1 and url_counts[url] == 1:
                owner[urls.index(url)] = tab_id  # unambiguous: follow it wherever it went
            else:
                leftover.append(tab_id)
        free = [i for i, o in enumerate(owner) if o is None]
        for tab_id, i in zip(leftover, free, strict=False):  # navigated in place, in order
            owner[i] = tab_id
        for i in free[len(leftover) :]:
            self._counter += 1
            owner[i] = f"t{self._counter}"
        self._order = [o for o in owner if o is not None]
        self._urls = dict(zip(self._order, urls, strict=True))
        if self._active_id not in self._order:
            self._active_id = self._order[0] if self._order else None

    async def _as(self, script: str) -> str:
        if self._osa is None:
            raise RuntimeError("backend not started; call start(profile) first")
        return await self._osa.run(script)

    async def _js(self, expression: str, tab_id: str | None = None) -> Any:
        """Evaluate a JS expression in the agent's tab and return its JSON value.

        A thrown error comes back as a value (``do JavaScript`` would otherwise just return
        ``missing value``) and is raised here.
        """
        wrapped = (
            "(() => { try { const __v = (" + expression + ");"
            " return JSON.stringify(__v === undefined ? null : __v); }"
            " catch (e) { return JSON.stringify({__bhErr: String((e && e.message) || e)}); } })()"
        )
        out = await self._tell(
            tab_id or self._marker(), f"  set r to do JavaScript {_as_string(wrapped)} in t"
        )
        try:
            value = json.loads(out)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"Safari returned no result for the page script ({out[:80]!r})"
            ) from None
        if isinstance(value, dict) and "__bhErr" in value:
            raise RuntimeError(f"JS error: {value['__bhErr']}")
        return value

    async def _setup_page(self) -> list:
        return await self._js(f"({_PAGE_SETUP_JS})({json.dumps(list(self._dialog_policy))})")

    async def _settle(self, max_s: float = 2.5) -> None:
        """Wait (bounded) until the page stops changing, by polling its mutation counter."""
        deadline = time.monotonic() + max_s
        last, stable_since = None, time.monotonic()
        while time.monotonic() < deadline:
            try:
                count, ready, _ = await self._setup_page()
            except Exception:  # noqa: BLE001 - navigating; try again
                count, ready = None, "loading"
            if count != last or ready == "loading":
                last, stable_since = count, time.monotonic()
            elif time.monotonic() - stable_since >= 0.3:
                return
            await asyncio.sleep(0.1)

    async def _after_action(self) -> None:
        await self._settle()
        for d in await self._js("(window.__bhDialogs || []).splice(0)") or []:
            self._log_dialog(d["type"], d["message"], d["handled"])

    async def _el_call(self, fn_js: str, ref: str, *args: Any) -> Any:
        arg_js = ", ".join(json.dumps(a) for a in args)
        found = f"({DEEP_FIND_JS.strip()})({json.dumps(normalize_ref(ref))})"
        expr = (
            f"(() => {{ const el = {found}; if (!el) return '__stale__';"
            f" return ({fn_js})(el{', ' + arg_js if arg_js else ''}); }})()"
        )
        result = await self._js(expr)
        if result == "__stale__":
            raise ValueError(
                f"ref {ref!r} is not on the current page; call snapshot() first "
                f"(refs are assigned by snapshot and become stale after navigation)"
            )
        return result

    # ----------------------------------------------------------------- navigation
    async def goto(self, url: str) -> PageInfo:
        mark = await self._mark_navigation()
        await self._tell(self._marker(), f"  set URL of t to {_as_string(url)}")
        await self._wait_navigation(mark)
        return await self.page_info()

    async def _mark_navigation(self) -> tuple[str | None, str | None]:
        """Tag the current document, so the wait can tell when a new one has replaced it."""
        mark = secrets.token_hex(6)
        try:
            href = await self._js(f"(window.__bhNav = {json.dumps(mark)}, location.href)")
            return mark, href
        except Exception:  # noqa: BLE001 - a page Safari won't script; fall back to the URL
            return None, None

    async def _wait_navigation(
        self, mark: tuple[str | None, str | None], timeout: float = 20.0
    ) -> None:
        token, before = mark
        deadline = time.monotonic() + timeout
        await asyncio.sleep(0.15)
        while time.monotonic() < deadline:
            try:
                nav, href, ready = await self._js(
                    "[window.__bhNav || null, location.href, document.readyState]"
                )
                replaced = nav != token if token is not None else href != before
                if replaced and ready != "loading":
                    break
            except Exception:  # noqa: BLE001 - mid-navigation
                pass
            await asyncio.sleep(0.15)
        await self._after_action()

    async def _history(self, js: str) -> PageInfo:
        mark = await self._mark_navigation()
        await self._js(f"({js}, true)")
        await self._wait_navigation(mark)
        return await self.page_info()

    async def back(self) -> PageInfo:
        return await self._history("history.back()")

    async def forward(self) -> PageInfo:
        return await self._history("history.forward()")

    async def reload(self) -> PageInfo:
        return await self._history("location.reload()")

    # ----------------------------------------------------------------- observation
    async def snapshot(self) -> Snapshot:
        raw = await self._js(f"({SNAPSHOT_JS})()")
        info = await self.page_info()
        return build_snapshot(info.url, info.title, raw or [], self._snapshot_max_chars)

    async def read_text(self) -> str:
        return await self._js("document.body ? document.body.innerText : ''") or ""

    async def page_info(self) -> PageInfo:
        url, title, ready = await self._js("[location.href, document.title, document.readyState]")
        return PageInfo(url=url, title=title, ready_state=str(ready))

    # ----------------------------------------------------------------- interaction
    async def click(self, ref: str) -> None:
        await self._setup_page()
        await self._el_call(_CLICK_JS, ref)
        await self._after_action()

    async def type(self, ref: str, text: str) -> None:
        await self._el_call(_TYPE_JS, ref, text, False)
        await self._after_action()

    async def fill(self, ref: str, text: str) -> None:
        await self._el_call(_TYPE_JS, ref, text, True)
        await self._after_action()

    async def press(self, keys: str) -> None:
        key = keys.split("+")[-1]
        await self._js(f"({_PRESS_JS})({json.dumps(_KEYS.get(key, key))})")
        await self._after_action()

    async def select(self, ref: str, value: str) -> None:
        await self._el_call(_SELECT_JS, ref, value)
        await self._after_action()

    async def hover(self, ref: str) -> None:
        await self._el_call(_HOVER_JS, ref)
        await self._after_action()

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
        before = await self._js("document.getElementsByTagName('*').length")
        result = await self._js(f"({SCROLL_JS})({json.dumps(arg)})")
        if isinstance(result, dict) and result.get("error") == "stale_ref":
            raise ValueError(f"ref {ref!r} is not on the current page; call snapshot() first")
        await self._after_action()
        result["new_elements"] = max(
            0, (await self._js("document.getElementsByTagName('*').length")) - before
        )
        return result

    def set_dialog_policy(self, action: str, prompt_text: str | None = None) -> None:
        super().set_dialog_policy(action, prompt_text)  # applied to the page on the next action

    # ------------------------------------------------------- escape hatches / optional
    async def eval_js(self, script: str) -> Any:
        self._require(self.capabilities().js_eval, "js_eval", "this backend disables JS eval")
        # do JavaScript can't await: start the work, then poll for a promise's result.
        key = json.dumps(secrets.token_hex(6))
        # Values are made JSON-safe: a Window or Node comes back as its string form.
        started = await self._js(
            "(() => { const safe = (x) => { if (x === undefined) return null;"
            " try { JSON.stringify(x); return x; } catch (e) { return String(x); } };"
            " let v = (" + script + "); if (typeof v === 'function') v = v();"
            " if (v && typeof v.then === 'function') {"
            " window.__bhAsync = {key: " + key + "};"
            " v.then((x) => { window.__bhAsync = {key: " + key + ", ok: safe(x)}; },"
            " (e) => { window.__bhAsync = {key: " + key + ", err: String(e)}; });"
            " return {__async: true}; }"
            " return {ok: safe(v)}; })()"
        )
        deadline = time.monotonic() + 30
        while isinstance(started, dict) and started.get("__async"):
            if time.monotonic() > deadline:
                raise RuntimeError("the script's promise didn't settle within 30s")
            await asyncio.sleep(0.1)
            started = await self._js(
                "(() => { const a = window.__bhAsync; if (!a || a.key !== " + key + ")"
                " return {lost: true}; return ('ok' in a || 'err' in a) ? a : {__async: true}; })()"
            )
            if isinstance(started, dict) and started.get("lost"):
                raise RuntimeError("the page navigated away before the script's promise settled")
        if isinstance(started, dict) and "err" in started:
            raise RuntimeError(f"JS error: {started['err']}")
        return started.get("ok") if isinstance(started, dict) else started

    async def screenshot(self, ref: str | None = None, annotated: bool = False) -> bytes:
        self._require(
            not annotated,
            "annotated_screenshots",
            "use a chromium engine for annotated screenshots",
        )
        # Show the active agent tab, then capture the agent's window by id (even if covered),
        # never whatever window happens to be in front.
        await self._tell(self._marker(), "  set current tab of w to t")
        if self._osa is None or self._window_id is None:
            raise RuntimeError("backend not started; call start(profile) first")
        return await self._osa.screenshot(self._window_id)

    # ----------------------------------------------------------------------- tabs
    async def tabs(self) -> list[TabInfo]:
        await self._resync()  # adopt popups the agent's pages opened, drop closed tabs
        out = []
        for tab_id in list(self._order):
            url, title = await self._js("[location.href, document.title]", tab_id)
            out.append(
                TabInfo(tab_id=tab_id, url=url, title=title, active=tab_id == self._active_id)
            )
        return out

    async def new_tab(self, url: str | None = None) -> TabInfo:
        tab_id = await self._open_tab("about:blank", activate=True)
        info = await self.goto(url) if url else await self.page_info()
        return TabInfo(tab_id=tab_id, url=info.url, title=info.title, active=True)

    async def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        self._active_id = tab_id
        await self._tell(tab_id, "  set current tab of w to t\n  set index of w to 1")

    async def close_tab(self, tab_id: str) -> None:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab {tab_id!r}")
        await self._tell(tab_id, "  close t", keep_url=False)
        self._order.remove(tab_id)
        self._urls.pop(tab_id, None)
        if self._active_id == tab_id:
            self._active_id = next(iter(self._tabs), None)

    # ------------------------------------------------------------------ introspection
    def capabilities(self) -> Capabilities:
        profile = self._profile or Profile(name="<unstarted>", backend=BackendType.SAFARI_ATTACH)
        return capabilities_for_profile(profile)
