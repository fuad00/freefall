"""Hands-free speech through the same session, without a physical microphone or input."""

import asyncio
import json
from unittest.mock import AsyncMock

from freefall.audio.vad import EnergyVAD
from freefall.config import Config
from freefall.server.session import HEADER, Session
from test_server import ack, client, send, until

# 40 ms, 24 kHz, mono PCM16. One utterance followed by enough quiet to close it.
VOICE = bytes([0, 16, 0, 240]) * 480
QUIET = bytes(len(VOICE))


async def audio(ws, pieces):
    for index, pcm in enumerate(pieces):
        await ws.send(HEADER.pack(2, index * 0.04, index) + pcm)


def test_pause_submits_each_request_until_turned_off():
    async def check():
        async with client(capabilities=["audio.handsfree"]) as (ws, session):
            session.cfg.stt = "fake:open Calculator"
            await send(ws, "input.audio.handsfree", on=True)
            for _ in range(2):
                await audio(ws, [QUIET] * 20 + [VOICE] * 12 + [QUIET] * 20)
                cmd = (await until(ws, "computer.commands"))["cmds"][0]
                assert cmd["line"] == 'open "Calculator"' and cmd["mode"] == "dry-run"
                await ack(ws, cmd)
                await until(ws, "task.updated", title="open Calculator", state="done")
            await audio(ws, [VOICE] * 8)  # partial third request
            await send(ws, "input.audio.handsfree", on=False)
            await send(ws, "input.audio.handsfree", on=True)
            await audio(ws, [QUIET] * 20)
            await send(ws, "input.audio.handsfree", on=False)
            await send(ws, "input.audio.end")
            await until(ws, "error", code="audio_empty")
            assert len(session.tasks.list()) == 2
            assert session.handsfree_vad is None and not session.audio

    asyncio.run(check())


def test_arming_handsfree_discards_early_push_to_talk_transcription(monkeypatch):
    async def check():
        started = asyncio.Event()
        cancelled = asyncio.Event()
        requests = iter(["open Calculator", "open Calendar"])

        async def transcribe(pcm, rate):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return next(requests)

        recognizer = AsyncMock()
        recognizer.transcribe.side_effect = transcribe
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *args: recognizer)
        async with client(capabilities=["audio.handsfree"]) as (ws, session):
            session.cfg.stt_early = "on"
            phrase = [VOICE] * 12 + [QUIET] * 20
            await audio(ws, phrase)  # pause before releasing push-to-talk
            await asyncio.wait_for(started.wait(), 2)
            await send(ws, "input.audio.handsfree", on=True)
            await asyncio.wait_for(cancelled.wait(), 2)
            assert not session.audio and session.early is None and not session.tasks.list()

            async def expect_open(app):
                cmd = (await until(ws, "computer.commands"))["cmds"][0]
                assert cmd["line"] == f'open "{app}"'
                await ack(ws, cmd)
                await until(ws, "task.updated", title=f"open {app}", state="done")

            await audio(ws, phrase)
            await expect_open("Calculator")
            await send(ws, "input.audio.handsfree", on=False)
            await audio(ws, phrase)
            await send(ws, "input.audio.end")
            await expect_open("Calendar")
            assert recognizer.transcribe.await_count == 3

    asyncio.run(check())


def test_off_cancels_an_inflight_transcription(monkeypatch):
    async def check():
        s = Session(Config())
        started = asyncio.Event()

        async def slow(pcm, rate):
            started.set()
            await asyncio.Event().wait()

        speech = AsyncMock()
        speech.transcribe.side_effect = slow
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *args: speech)
        s.capabilities.add("audio.handsfree")
        s.start = AsyncMock()
        try:
            await s.receive(json.dumps({"type": "input.audio.handsfree", "data": {"on": True}}))
            for pcm in [VOICE] * 8 + [QUIET] * 20:
                s.media(HEADER.pack(2, 0, 1) + pcm)
            await asyncio.wait_for(started.wait(), 2)
            await s.receive(json.dumps({"type": "input.audio.handsfree", "data": {"on": False}}))
            s.start.assert_not_called()
            assert s.spoken_worker is None and not s.spoken_queue
        finally:
            await s.close()

    asyncio.run(check())


def test_overlong_speech_waits_for_a_pause_before_accepting_another_command():
    vad = EnergyVAD(rate=24000, hangover_ms=160, max_utterance_s=1, discard_overlong=True)

    def kinds(pieces):
        return [event.kind for pcm in pieces for event in vad.feed(pcm, emit_speech=False)]

    assert kinds([VOICE] * 45 + [QUIET] * 10) == ["start", "overlong"]
    assert kinds([VOICE] * 6 + [QUIET] * 10) == ["start", "end"]


def test_a_second_phrase_waits_for_the_previous_action(monkeypatch):
    async def check():
        recognizer = AsyncMock()
        heard_second = asyncio.Event()
        phrases = iter(["open Calculator", "open Safari"])

        async def transcribe(pcm, rate):
            text = next(phrases)
            if text == "open Safari":
                heard_second.set()
            return text

        recognizer.transcribe.side_effect = transcribe
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *args: recognizer)
        async with client(capabilities=["audio.handsfree"]) as (ws, s):
            await send(ws, "input.audio.handsfree", on=True)
            await audio(ws, [VOICE] * 10 + [QUIET] * 20)
            first = (await until(ws, "computer.commands"))["cmds"][0]
            await audio(ws, [VOICE] * 10 + [QUIET] * 20)
            await asyncio.wait_for(heard_second.wait(), 2)
            assert len(s.tasks.list()) == 1
            await ack(ws, first)
            second = (await until(ws, "computer.commands"))["cmds"][0]
            assert [first["line"], second["line"]] == ['open "Calculator"', 'open "Safari"']
            await ack(ws, second)
            await until(ws, "task.updated", title="open Safari", state="done")

    asyncio.run(check())


def test_hesitation_does_not_start_another_handsfree_task():
    async def check():
        s = Session(Config(stt="fake:Mm-hmm."))
        s.start = AsyncMock()
        try:
            await s.listen(VOICE * 60, handsfree=True)
            s.start.assert_not_called()
            s.cfg.stt = "fake:Type mm-hmm."
            await s.listen(VOICE * 60, handsfree=True)
            s.start.assert_awaited_once_with("Type mm-hmm.", user=True)
        finally:
            await s.close()

    asyncio.run(check())


def test_spoken_stop_interrupts_an_action_with_another_phrase_waiting(monkeypatch):
    async def check():
        recognizer = AsyncMock()
        recognizer.transcribe.side_effect = ["open Calculator", "open Safari", "stop"]
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *args: recognizer)
        async with client(capabilities=["audio.handsfree"]) as (ws, session):
            await send(ws, "input.audio.handsfree", on=True)
            phrase = [VOICE] * 10 + [QUIET] * 20
            await audio(ws, phrase)
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == 'open "Calculator"'
            # Hold the first command's receipt. The spoken stop must reach the
            # session even though the next normal request is waiting for it.
            await audio(ws, phrase * 2)
            await until(ws, "task.updated", title="open Calculator", state="stopped")
            assert recognizer.transcribe.await_count == 3
            assert len(session.tasks.list()) == 1

    asyncio.run(check())


def test_turning_off_discards_waiting_phrases_and_preserves_the_running_action(monkeypatch):
    async def check():
        recognizer = AsyncMock()
        heard = asyncio.Event()

        async def transcribe(pcm, rate):
            heard.set()
            return "open Calculator"

        recognizer.transcribe.side_effect = transcribe
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *args: recognizer)
        async with client(capabilities=["audio.handsfree"]) as (ws, session):
            await send(ws, "input.audio.handsfree", on=True)
            phrase = [VOICE] * 10 + [QUIET] * 20
            await audio(ws, phrase)
            active = (await until(ws, "computer.commands"))["cmds"][0]
            for _ in range(4):
                heard.clear()
                await audio(ws, phrase)
                await asyncio.wait_for(heard.wait(), 2)
            error = await until(ws, "error", code="audio")
            assert "Three spoken requests are waiting" in error["message"]
            assert recognizer.transcribe.await_count == 5
            await send(ws, "input.audio.handsfree", on=False)
            await ack(ws, active)
            await until(ws, "task.updated", title="open Calculator", state="done")
            assert len(session.tasks.list()) == 1
            assert not session.waiting_phrases and session.phrase_worker is None

    asyncio.run(check())


def test_handsfree_keeps_an_in_phrase_pause_and_finishes_after_half_a_second():
    async def check():
        session = Session(Config())
        try:
            await session.clear_handsfree(enabled=True)
            vad = session.handsfree_vad

            def events(pieces):
                return [ev.kind for block in pieces for ev in vad.feed(block, emit_speech=False)]

            assert events([VOICE] * 6 + [QUIET] * 10 + [VOICE] * 5) == ["start"]
            assert events([QUIET] * 12) == []
            assert events([QUIET]) == ["end"]
        finally:
            await session.close()

    asyncio.run(check())
