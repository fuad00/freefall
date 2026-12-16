import asyncio
import threading

from freefall.audio.stream import Recording
from freefall.audio.stt import voice_stays_local
from freefall.audio.gigaam_stream import Speech
from freefall.audio.voice import VoicePipeline
from freefall.config import Config


class ChunkStream:
    def __init__(self, rate):
        self.rate = rate
        self.parts = []
        self.text = ""
        self.closed = False

    async def feed(self, pcm, *, final=False):
        if pcm:
            self.parts.append(pcm)
        if final:
            self.text += " final"
        return self.text

    async def close(self):
        self.closed = True


class StreamingSTT:
    name = "gigaam:v4-stream"

    def __init__(self):
        self.streams = []
        self.transcribe_calls = 0

    def create_stream(self, rate):
        stream = ChunkStream(rate)
        self.streams.append(stream)
        return stream

    async def transcribe(self, pcm, rate):
        self.transcribe_calls += 1
        raise AssertionError("streaming STT must not re-decode the full recording")


def test_recording_orders_chunks_and_flushes_once():
    async def run():
        stt = StreamingSTT()
        recording = Recording(stt, 24000)
        recording.push(b"\x01\x00")
        recording.push(b"\x02\x00")
        result = await recording.finish()
        assert result == " final"
        assert stt.streams[0].parts == [b"\x01\x00", b"\x02\x00"]
        assert stt.streams[0].closed
        assert await recording.finish() == result

    asyncio.run(run())


def test_recording_snapshot_waits_for_queued_audio_without_feeding_barrier():
    async def run():
        class CountingStream(ChunkStream):
            async def feed(self, pcm, *, final=False):
                if pcm:
                    self.parts.append(pcm)
                    self.text = str(len(self.parts))
                if final:
                    self.text += " final"
                return self.text

        class CountingSTT(StreamingSTT):
            def create_stream(self, rate):
                stream = CountingStream(rate)
                self.streams.append(stream)
                return stream

        stt = CountingSTT()
        recording = Recording(stt, 24000)
        recording.push(b"\x01\x00")
        assert await recording.snapshot() == "1"
        recording.push(b"\x02\x00")
        assert await recording.snapshot() == "2"
        assert stt.streams[0].parts == [b"\x01\x00", b"\x02\x00"]
        assert await recording.finish() == "2 final"

    asyncio.run(run())


def test_recording_cancel_closes_underlying_stream():
    async def run():
        stt = StreamingSTT()
        recording = Recording(stt, 24000)
        await recording.close()
        assert stt.streams[0].closed

    asyncio.run(run())


def test_streaming_gigaam_is_local_for_live_mode_guard():
    assert voice_stays_local(Config(stt="gigaam:v4-stream"))


def test_cancelled_worker_is_joined_before_stream_lock_releases():
    async def run():
        entered = threading.Event()
        release = threading.Event()
        speech = Speech(None, 16000)

        def slow_work():
            entered.set()
            release.wait()
            return "finished"

        task = asyncio.create_task(speech._work(slow_work))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancellation was swallowed")

    asyncio.run(run())


def test_recording_bounds_audio_and_propagates_worker_failure():
    async def run():
        stt = StreamingSTT()
        recording = Recording(stt, 24000, max_bytes=2)
        recording.push(b"\x01\x00")
        try:
            recording.push(b"\x02\x00")
        except ValueError as exc:
            assert "audio limit" in str(exc)
        else:
            raise AssertionError("audio cap was not enforced")
        await recording.close()

        class BrokenStream(ChunkStream):
            async def feed(self, pcm, *, final=False):
                raise RuntimeError("decode failed")

        class BrokenSTT(StreamingSTT):
            def create_stream(self, rate):
                stream = BrokenStream(rate)
                self.streams.append(stream)
                return stream

        broken = Recording(BrokenSTT(), 24000)
        broken.push(b"\x01\x00")
        try:
            await broken.finish()
        except RuntimeError as exc:
            assert str(exc) == "decode failed"
        else:
            raise AssertionError("worker failure was hidden")

    asyncio.run(run())


def test_recording_cancelled_finish_aborts_and_joins_backend_worker():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        class SlowStream(ChunkStream):
            async def feed(self, pcm, *, final=False):
                if pcm:
                    entered.set()
                    await release.wait()
                return await super().feed(pcm, final=final)

        class SlowSTT(StreamingSTT):
            def create_stream(self, rate):
                stream = SlowStream(rate)
                self.streams.append(stream)
                return stream

        recording = Recording(SlowSTT(), 24000)
        recording.push(b"\x01\x00")
        await entered.wait()
        finish = asyncio.create_task(recording.finish())
        await asyncio.sleep(0)
        finish.cancel()
        await asyncio.sleep(0)
        assert not recording.stream.closed
        release.set()
        try:
            await finish
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("finish cancellation was lost")
        assert recording.stream.closed

    asyncio.run(run())


class VoiceStream(ChunkStream):
    async def feed(self, pcm, *, final=False):
        if pcm:
            self.parts.append(pcm)
        if final:
            self.text += "open Telegram"
        return self.text


class VoiceSTT(StreamingSTT):
    def create_stream(self, rate):
        stream = VoiceStream(rate)
        self.streams.append(stream)
        return stream


def test_voice_pipeline_uses_incremental_stream_not_snapshots():
    async def run():
        stt = VoiceSTT()
        # Above VAD threshold: 150 ms speech then silence to flush the utterance.
        speech = b"\x10\x20" * (16000 * 150 // 1000)
        silence = bytes(16000 * 600 // 1000 * 2)

        async def chunks():
            yield speech[: 16000 * 60 // 1000 * 2], 16000
            yield speech[16000 * 60 // 1000 * 2 :], 16000
            yield silence, 16000

        events = await VoicePipeline(stt, decider=None, partial_every_s=0).run(chunks())
        assert [event.text for event in events if event.kind == "final"] == ["open Telegram"]
        assert len(stt.streams) == 1
        assert b"".join(stt.streams[0].parts) == speech + silence
        assert stt.transcribe_calls == 0

    asyncio.run(run())


def test_voice_pipeline_closes_stream_on_input_error():
    async def run():
        stt = VoiceSTT()

        async def chunks():
            yield b"\x10\x20" * (16000 * 120 // 1000), 16000
            raise OSError("input disconnected")

        try:
            await VoicePipeline(stt, decider=None, partial_every_s=100).run(chunks())
        except OSError as exc:
            assert str(exc) == "input disconnected"
        else:
            raise AssertionError("input failure was swallowed")
        assert len(stt.streams) == 1
        assert stt.streams[0].closed

    asyncio.run(run())


def test_voice_pipeline_splits_a_single_oversized_input_chunk():
    async def run():
        stt = VoiceSTT()
        # A single input chunk must not bypass EnergyVAD's 20-second cap.
        pcm = b"\x10\x20" * (16000 * 21)

        async def chunks():
            yield pcm, 16000

        await VoicePipeline(stt, decider=None, partial_every_s=100).run(chunks())
        assert len(stt.streams) >= 2
        assert all(sum(map(len, stream.parts)) <= 16000 * 2 * 20 for stream in stt.streams)
        assert stt.transcribe_calls == 0

    asyncio.run(run())
