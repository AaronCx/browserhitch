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
