"""MCP Session lifecycle: a backend whose start() fails must be torn down, not leaked."""

from __future__ import annotations

import pytest

from browserhitch import mcp_server
from browserhitch.models import BackendType, Profile
from browserhitch.profiles import Config


class _FailingBackend:
    name = "playwright_launch"

    def __init__(self) -> None:
        self.stopped = False

    async def start(self, profile: Profile) -> None:
        raise RuntimeError("browser crashed during launch")

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_failed_start_stops_the_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = Profile(name="p", backend=BackendType.PLAYWRIGHT_LAUNCH, engine="chromium")
    backend = _FailingBackend()
    monkeypatch.setattr(mcp_server, "_create_backend", lambda *_: backend)

    session = mcp_server.Session()
    session._config = Config(default_profile="p", snapshot_max_chars=8000, profiles={"p": profile})

    with pytest.raises(RuntimeError, match="crashed"):
        await session.open("p", None)
    assert backend.stopped is True
    assert session.backend is None  # nothing half-started is left as the active session


def test_http_server_keeps_one_browser_across_client_sessions() -> None:
    """Over HTTP, clients like LM Studio reconnect every turn; the per-session lifespan hook
    (which stops the browser) must not be installed, or the page is lost between turns."""
    stdio = mcp_server.build_server()
    http = mcp_server.build_server(close_on_disconnect=False, host="127.0.0.1", port=8931)
    assert stdio.settings.lifespan is not None
    assert http.settings.lifespan is None
    assert (http.settings.host, http.settings.port) == ("127.0.0.1", 8931)


class _GrowingBackend:
    """Fake backend whose page gains an element on the third snapshot."""

    def __init__(self) -> None:
        self.calls = 0

    async def snapshot(self):  # noqa: ANN201
        from browserhitch.snapshot import build_snapshot

        self.calls += 1
        nodes = [{"ref": "e1", "role": "button", "name": "Load data", "depth": 0}]
        if self.calls >= 3:
            nodes.append({"ref": "e2", "role": "text", "name": "Data loaded!", "depth": 0})
        return build_snapshot("u", "t", nodes, 8000)

    async def read_text(self) -> str:
        return ""


@pytest.mark.asyncio
async def test_wait_for_without_text_returns_whatever_appears_next() -> None:
    found = await mcp_server.wait_for_text(_GrowingBackend(), None, timeout_s=5)
    assert found["found"] is True
    assert found["text"] == '- text "Data loaded!" @e2'  # only the new element, not the button


@pytest.mark.asyncio
async def test_wait_for_with_text_does_not_match_role_names() -> None:
    found = await mcp_server.wait_for_text(_GrowingBackend(), "button", timeout_s=0.5)
    assert found["found"] is False  # "button" is a role here, not text on the page


def test_upload_paths_must_be_inside_allowed_folders(tmp_path) -> None:
    allowed = tmp_path / "uploads"
    allowed.mkdir()
    ok = allowed / "a.txt"
    ok.write_text("x")
    secret = tmp_path / "id_ed25519"
    secret.write_text("key")
    assert mcp_server.vet_upload_paths([str(ok)], (str(allowed),)) == [str(ok.resolve())]
    with pytest.raises(ValueError, match="outside the allowed"):
        mcp_server.vet_upload_paths([str(secret)], (str(allowed),))
    with pytest.raises(ValueError, match="outside the allowed"):
        mcp_server.vet_upload_paths([str(allowed / ".." / "id_ed25519")], (str(allowed),))
    with pytest.raises(ValueError, match="uploads are off"):
        mcp_server.vet_upload_paths([str(ok)], ())


@pytest.mark.asyncio
async def test_http_bearer_token_middleware() -> None:
    seen = []

    async def app(scope, receive, send):  # noqa: ANN001
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    guard = mcp_server.BearerTokenMiddleware(app, "s3cret")

    async def call(headers):  # noqa: ANN001, ANN202
        sent = []

        async def send(msg):  # noqa: ANN001
            sent.append(msg)

        await guard({"type": "http", "path": "/mcp", "headers": headers}, None, send)
        return sent[0]["status"]

    assert await call([]) == 401
    assert await call([(b"authorization", b"Bearer wrong")]) == 401
    assert await call([(b"authorization", b"Bearer s3cret")]) == 200
    assert seen == ["/mcp"]


def test_http_refuses_an_empty_token(tmp_path, monkeypatch, capsys) -> None:
    from browserhitch.mcp_server import main

    empty = tmp_path / "token"
    empty.write_text("\n", "utf-8")
    assert main(["--http", "--token-file", str(empty)]) == 2
    monkeypatch.setenv("BROWSERHITCH_TOKEN", "")
    assert main(["--http"]) == 2
    assert "refusing to serve without auth" in capsys.readouterr().err
