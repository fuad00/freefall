import asyncio
import json
import struct

import pytest

from freefall.audio.stream import Recording
from freefall.config import Config
from freefall.server.session import Session

HEADER = struct.Struct(">BdI")


class FakeStream:
    def __init__(self, rate):
        self.rate = rate
        self.parts = []
        self.closed = False

    async def feed(self, pcm, *, final=False):
        if pcm:
            self.parts.append(pcm)
        return "speech" if final else ""

    async def close(self):
        self.closed = True


class FakeSTT:
    name = "gigaam:v4-stream"

    def __init__(self):
        self.streams = []

    def create_stream(self, rate):
        stream = FakeStream(rate)
        self.streams.append(stream)
        return stream

    async def transcribe(self, pcm, rate):
        raise AssertionError("stream mode must not fall back to full-buffer transcription")


def test_session_owns_a_recording_wrapper_and_finishes_one_utterance(monkeypatch):
    async def run():
        session = Session(Config())
        session.cfg.stt = "gigaam:v4-stream"
        stt = FakeSTT()
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_args: stt)
        # Use recognizable PCM while retaining valid mono PCM16.
        first, second = b"\x01\x00" * 10, b"\x02\x00" * 10
        session.media(HEADER.pack(2, 0.0, 1) + first)
        assert isinstance(session._recording, Recording)
        session.media(HEADER.pack(2, 0.1, 2) + second)
        recording, session._recording = session._recording, None
        assert recording is not None
        result = await recording.finish()
        assert result == "speech"
        assert stt.streams[0].rate == 24000
        assert stt.streams[0].parts == [first, second]
        assert stt.streams[0].closed
        assert bytes(session.audio) == first + second

    asyncio.run(run())


def test_session_malformed_chunk_aborts_and_closes_active_recording(monkeypatch):
    async def run():
        session = Session(Config())
        session.cfg.stt = "gigaam:v4-stream"
        stt = FakeSTT()
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_args: stt)
        session.media(HEADER.pack(2, 0.0, 1) + b"\x01\x00" * 10)
        with pytest.raises(ValueError, match="invalid PCM16"):
            session.media(HEADER.pack(2, 0.1, 2) + b"\x01")
        assert session._recording is None
        assert not session.audio
        await asyncio.gather(*tuple(session._recording_cleanup))
        assert stt.streams[0].closed

    asyncio.run(run())


def test_stop_after_audio_end_before_listen_starts_closes_recording(monkeypatch):
    async def run():
        session = Session(Config())
        session.cfg.stt = "gigaam:v4-stream"
        stt = FakeSTT()
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_args: stt)
        session.media(HEADER.pack(2, 0.0, 1) + b"\x10\x20" * 100)
        await session.receive(json.dumps({"type": "input.audio.end", "data": {}}))
        # receive has not yielded to the newly scheduled transcription yet.
        await session.stop(notify=False)
        assert session.transcription.cancelled()
        assert stt.streams[0].closed
        assert not session._recording_cleanup

    asyncio.run(run())


def test_busy_audio_end_discards_stream_before_next_utterance(monkeypatch):
    async def run():
        session = Session(Config())
        session.cfg.stt = "gigaam:v4-stream"
        stt = FakeSTT()
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_args: stt)
        busy = asyncio.get_running_loop().create_future()
        session.transcription = busy
        session.media(HEADER.pack(2, 0.0, 1) + b"\x10\x20" * 100)
        await session.receive(json.dumps({"type": "input.audio.end", "data": {}}))
        assert not session.audio
        assert session._recording is None
        await asyncio.gather(*tuple(session._recording_cleanup))
        assert stt.streams[0].closed
        busy.set_result(None)
        next_pcm = b"\x30\x40" * 100
        session.media(HEADER.pack(2, 0.1, 2) + next_pcm)
        recording, session._recording = session._recording, None
        assert len(stt.streams) == 2
        await recording.finish()
        assert stt.streams[1].parts == [next_pcm]

    asyncio.run(run())
