"""safari_attach logic that needs no Mac: tab re-mapping and the SSH helper protocol."""

from __future__ import annotations

import asyncio
import json

import pytest

from browserhitch.backends.safari_attach import SafariAttachBackend, _Osascript


def _backend(tabs: list[tuple[str, str]], window_urls: list[str]) -> SafariAttachBackend:
    be = SafariAttachBackend()
    be._window_id = 7
    be._order = [t for t, _ in tabs]
    be._urls = dict(tabs)
    be._active_id = be._order[0]
    be._counter = len(tabs)

    async def exists() -> bool:
        return True

    async def urls() -> list[str]:
        return window_urls

    be._window_exists = exists  # type: ignore[method-assign]
    be._window_urls = urls  # type: ignore[method-assign]
    return be


@pytest.mark.parametrize(
    ("tabs", "window_urls", "order", "urls"),
    [
        # A popup opens right beside its opener, not at the end: the later tab keeps its id.
        (
            [("t1", "a"), ("t2", "c")],
            ["a", "b", "c"],
            ["t1", "t3", "t2"],
            ["a", "b", "c"],
        ),
        # A closed tab is dropped; the remaining one is followed to its new position.
        ([("t1", "a"), ("t2", "b")], ["b"], ["t2"], ["b"]),
        # A tab that navigated in place keeps its id.
        ([("t1", "a"), ("t2", "b")], ["x", "b"], ["t1", "t2"], ["x", "b"]),
        # Reordered tabs are followed by URL.
        ([("t1", "a"), ("t2", "b")], ["b", "a"], ["t2", "t1"], ["b", "a"]),
    ],
)
@pytest.mark.asyncio
async def test_resync_follows_tabs_by_url(tabs, window_urls, order, urls) -> None:
    be = _backend(tabs, window_urls)
    await be._resync()
    assert be._order == order
    assert [be._urls[t] for t in be._order] == urls


class _FakeSSH:
    """Stands in for the SSH process: replies are queued up front."""

    def __init__(self, replies: list[dict]) -> None:
        self.returncode = None
        self.sent: list[dict] = []
        self.stdout = asyncio.StreamReader()
        for r in replies:
            self.stdout.feed_data((json.dumps(r) + "\n").encode())
        fake = self

        class _In:
            def write(self, data: bytes) -> None:
                fake.sent.append(json.loads(data))

            async def drain(self) -> None:
                return None

        self.stdin = _In()


@pytest.mark.asyncio
async def test_ssh_helper_skips_replies_to_abandoned_requests() -> None:
    osa = _Osascript("me@mac", "ssh")
    # A reply to an earlier request (one that timed out) arrives first and must be skipped.
    osa._seq = 1
    osa._proc = _FakeSSH(  # type: ignore[assignment]
        [
            {"id": 1, "out": "stale\n", "err": "", "code": 0},
            {"id": 2, "out": "fresh\n", "err": "", "code": 0},
        ]
    )
    assert await osa.run("return 1") == "fresh"
    assert osa._proc.sent[0]["id"] == 2  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_ssh_helper_timeout_is_reported_as_a_possible_dialog() -> None:
    osa = _Osascript("me@mac", "ssh")
    osa._proc = _FakeSSH([{"id": 1, "out": "", "err": "timed out", "code": 124}])  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="dialog"):
        await osa.run("return 1")
