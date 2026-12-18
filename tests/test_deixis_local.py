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
