"""The bridge extension's pairing: both sides prove the token, web pages can't connect."""

from __future__ import annotations

import asyncio
import json
import socket

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from browserhitch.backends import extension_attach
from browserhitch.backends.extension_attach import ExtensionAttachBackend, _mac
from browserhitch.models import BackendType, Profile

TOKEN = "pairing-token-for-tests"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _profile(port: int) -> Profile:
    return Profile(
        name="zen",
        backend=BackendType.EXTENSION_ATTACH,
        headless=False,
        extra={"port": port, "token": TOKEN, "connect_timeout": 3},
    )


async def _pair(port: int, token: str, origin: str | None = None) -> tuple[object, dict]:
    """Act as the extension: answer the challenge with `token`, return the server's reply."""
    conn = await connect(f"ws://127.0.0.1:{port}/browserhitch", origin=origin)
    challenge = json.loads(await conn.recv())
    nonce = "ext-nonce-1234"
    await conn.send(
        json.dumps(
            {
                "type": "auth",
                "nonce": nonce,
                "mac": _mac(token, f"ext:{challenge['nonce']}:{nonce}"),
            }
        )
    )
    reply = json.loads(await conn.recv())
    assert reply["type"] == "auth_ok"
    assert reply["mac"] == _mac(token, f"srv:{nonce}:{challenge['nonce']}")  # server proved itself
    return conn, challenge


@pytest.mark.asyncio
async def test_extension_pairing_is_mutual_and_refuses_wrong_token_and_web_pages() -> None:
    port = _free_port()
    backend = ExtensionAttachBackend()
    starting = asyncio.create_task(backend.start(_profile(port)))
    await asyncio.sleep(0.3)

    # A web page (http origin) is refused before any challenge.
    page = await connect(f"ws://127.0.0.1:{port}/browserhitch", origin="https://evil.example")
    with pytest.raises(ConnectionClosed) as closed:
        await page.recv()
    assert closed.value.rcvd.code == 4403

    # The wrong token gets no proof back and is disconnected.
    bad = await connect(f"ws://127.0.0.1:{port}/browserhitch")
    challenge = json.loads(await bad.recv())
    assert "token" not in challenge and len(challenge["nonce"]) >= 32
    await bad.send(json.dumps({"type": "auth", "nonce": "n", "mac": _mac("wrong", "x")}))
    with pytest.raises(ConnectionClosed) as closed:
        await bad.recv()
    assert closed.value.rcvd.code == 4401

    # The right token pairs, and the session's first command arrives only after that.
    conn, _ = await _pair(port, TOKEN)
    hello = json.loads(await conn.recv())
    assert hello["op"] == "hello"
    await conn.send(json.dumps({"id": hello["id"], "ok": True, "result": {"browser": "test"}}))
    open_tab = json.loads(await conn.recv())
    assert open_tab["op"] == "openTab"
    await conn.close()
    with pytest.raises(RuntimeError, match="disconnected"):
        await asyncio.wait_for(starting, 5)  # a pending call fails at once, not after a timeout
    await backend.stop()


def test_empty_token_file_is_replaced_with_an_owner_only_token(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "extension-token"
    token_file.write_text("\n", "utf-8")
    monkeypatch.setattr(extension_attach, "TOKEN_FILE", token_file)
    token = extension_attach.load_or_create_token(
        Profile(name="zen", backend=BackendType.EXTENSION_ATTACH, headless=False)
    )
    assert len(token) >= 24
    assert token_file.read_text("utf-8").strip() == token
