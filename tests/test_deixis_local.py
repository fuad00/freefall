import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.config import Config
from freefall.point import PointerError, get_pointer
from freefall.point import deixis
from freefall.server.session import Session
from freefall.types import Frame


def test_only_local_pointer_gets_screen_capture():
    cfg = Config(pointer="deixis:local")
    assert Session(cfg, ws=Mock()).pointer().name == "deixis:local"
    assert Session(cfg).pointer() is None
    assert Session(Config(pointer="dexter"), ws=Mock()).pointer() is None


@pytest.mark.parametrize("bad", [b'{"x":12,"y":1001}', b'{"x":true,"y":1}', b'{}', b'{"x":2,"y":1} extra'])
def test_invalid_grounding_fails_closed(bad):
    with pytest.raises(PointerError):
        deixis._local_reply(bad)


@pytest.mark.parametrize("stop", [False, True])
def test_click_is_converted_once_and_interruptible(monkeypatch, stop):
    ptr = get_pointer("deixis:local", Config())
    ring = Mock()
    ring.newest.return_value = Frame(b"frame", 1200, 700, 0)
    monkeypatch.setattr(deixis, "local_click", AsyncMock(return_value={"x": 500, "y": 250}))
    send = AsyncMock(return_value=True)
    result = asyncio.run(ptr.point("Click the label", frames=ring, dispatch=send, should_stop=Mock(side_effect=[False, stop])))
    if stop:
        send.assert_not_awaited()
    else:
        send.assert_awaited_once_with("click 600 175 left")
        assert result.status == "done"


def test_resident_reuses_server_and_sends_fresh_frames(monkeypatch):
    import httpx

    async def run():
        worker = deixis.Resident()
        proc = Mock(returncode=None, wait=AsyncMock())
        spawn = AsyncMock(return_value=proc)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(deixis, "local_files", lambda: ("binary", "model", "projector"))
        monkeypatch.setattr(deixis.tempfile, "mkdtemp", lambda **kw: "/tmp/fake")
        sent = []

        def handler(request):
            if request.url.path == "/health":
                return httpx.Response(200)
            sent.append(request.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"x": 12, "y": 400}'}}]})

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(handler))
        await worker.ready()
        for frame in (b"first", b"second"):
            assert await worker.infer("target", frame) == {"x": 12, "y": 400}
        assert len(sent) == 2 and sent[0] != sent[1]
        spawn.assert_awaited_once()
        await worker.close()
        proc.stdin.close.assert_called_once()
        proc.wait.assert_awaited_once()

    asyncio.run(run())
