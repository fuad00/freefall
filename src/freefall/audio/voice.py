"""Voice pipeline: audio chunks -> VAD -> partial + final STT ->
`addressed_to_agent` decision -> utterance callbacks.

Acting before the utterance ends: while speech is ongoing we transcribe the
audio so far every `partial_every_s`. As soon as a partial is judged
addressed to the agent with p >= `act_threshold`, `on_intent(partial)` fires
and the brain can start. The final transcript is delivered later through
`on_final` so the brain can correct course.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

from ..decide import base as dq
from ..decide.base import Decider
from .early import EarlyTranscriber
from .stt import STT
from .stream import Recording
from .utterance import clean_transcript
from .vad import EnergyVAD

INTENT_COMPLETE = dq.Question(
    name="intent_complete",
    kind="predicate",
    instructions=(
        "This is a partial live transcript; the speaker may still be talking. Does it "
        "already contain a complete, actionable request (what to do and on what), so an "
        "assistant could start acting now without waiting for the rest?"
    ),
)


@dataclass
class VoiceEvent:
    kind: str  # partial | intent | final | ignored | stt_error
    text: str
    t: float  # seconds since pipeline start
    probability: float | None = None
    stt_ms: float = 0.0
    decide_ms: float = 0.0


class TranscriptionFailed(RuntimeError):
    """Speech was heard but could not be transcribed: not the same as silence
    or speech meant for someone else (public issue #166)."""


class VoiceDecisionFailed(RuntimeError):
    """The decider could not judge a final transcript and no request was accepted."""


def stt_failure_reason(exc: BaseException) -> str:
    """A short reason for a failed transcription: a status code or the kind of
    failure, never the provider's response text."""
    import httpx

    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "no server answered"
    if isinstance(exc, httpx.TransportError):
        return "network error"
    text = str(exc)
    if m := re.search(r"\bHTTP (\d{3})\b", text):
        return f"HTTP {m.group(1)}"
    if "no API key" in text:
        return "no API key"
    return type(exc).__name__


@dataclass
class VoicePipeline:
    stt: STT
    decider: Decider | None
    partial_every_s: float = 1.0
    act_threshold: float = 0.7
    min_words_for_intent: int = 4
    # Transcribe the final in the VAD's hangover pause (audio/early.py).
    early: bool = False
    events: list[VoiceEvent] = field(default_factory=list)
    # Reasons of the final transcriptions that failed (stt_failure_reason).
    stt_failures: list[str] = field(default_factory=list)
    had_final_decision_failure: bool = field(default=False, init=False)
    on_intent: Callable[[str], Awaitable[None] | None] | None = None
    on_final: Callable[[str], Awaitable[None] | None] | None = None

    async def _addressed(self, text: str, partial: bool = False) -> tuple[float | None, float]:
        """P(addressed to agent). For partials, batch `intent_complete` in the
        same call and return the smaller of the two probabilities, so we only
        act early once the request itself is already clear."""
        if self.decider is None:
            return 1.0, 0.0
        questions = [dq.addressed_to_agent()]
        if partial:
            questions.append(INTENT_COMPLETE)
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(5.0):
                answers = await self.decider.decide(questions, text=text)
            probs = [a.probability for a in answers if a.probability is not None]
            return (min(probs) if probs else None), (time.perf_counter() - t0) * 1000
        except Exception:
            return None, (time.perf_counter() - t0) * 1000

    async def _emit(self, cb, text: str) -> None:
        if cb is None:
            return
        r = cb(text)
        if asyncio.iscoroutine(r):
            await r

    async def run(self, chunks: AsyncIterator[tuple[bytes, int]]) -> list[VoiceEvent]:
        start = time.monotonic()
        vad: EnergyVAD | None = None
        last_partial = 0.0
        self.had_final_decision_failure = False
        self._fired = False
        pending: asyncio.Task | None = None
        pending_fired = False
        accept_partials = False
        early: EarlyTranscriber | None = None
        recording: Recording | None = None
        stream_fed = 0
        callbacks = set()
        pre = []
        active = False
        active_bytes = 0

        def callback_done(task):
            callbacks.discard(task)
            if not task.cancelled():
                task.exception()

        async def partial(pcm: bytes, rate: int) -> None:
            nonlocal pending_fired
            t0 = time.perf_counter()
            try:
                if recording is not None:
                    text = await recording.snapshot()
                else:
                    text = await self.stt.transcribe(pcm, rate)
                text = clean_transcript(text)
            except Exception:
                return
            if not accept_partials:
                return
            stt_ms = (time.perf_counter() - t0) * 1000
            ev = VoiceEvent("partial", text, time.monotonic() - start, stt_ms=stt_ms)
            self.events.append(ev)
            if self._fired or len(text.split()) < self.min_words_for_intent:
                return
            p, dms = await self._addressed(text, partial=True)
            if accept_partials and p is not None and p >= self.act_threshold and not self._fired:
                self._fired = True
                pending_fired = True
                self.events.append(VoiceEvent("intent", text, time.monotonic() - start, p, stt_ms, dms))
                callback = asyncio.create_task(self._emit(self.on_intent, text))
                callbacks.add(callback)
                callback.add_done_callback(callback_done)

        async def finish_utterance(pcm: bytes, rate: int) -> None:
            nonlocal pending, recording, stream_fed, accept_partials, early
            # A recognizer or decider may still return a result when cancelled.
            accept_partials = False
            # Stop unpublished partials. An intent callback that already
            # started may need the final transcript before it can return.
            if pending is not None and not pending_fired:
                if pending.done():
                    await pending
                else:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                pending = None
            if recording is not None:
                current, recording = recording, None
                try:
                    tail = pcm[stream_fed:]
                    if tail:
                        current.push(tail)
                    try:
                        text = await current.finish()
                    finally:
                        await current.close()
                    await self._final_text(clean_transcript(text), start, 0.0)
                except Exception as exc:
                    reason = stt_failure_reason(exc)
                    self.stt_failures.append(reason)
                    self.events.append(VoiceEvent("stt_error", reason, time.monotonic() - start))
                finally:
                    stream_fed = 0
            else:
                current, early = early, None
                await self._final(pcm, rate, start, current)
            self._fired = False

        try:
            async for pcm, rate in chunks:
                if type(rate) is not int or rate <= 0 or len(pcm) % 2:
                    raise ValueError("invalid PCM16 or sample rate")
                if vad is None:
                    vad = EnergyVAD(rate=rate)
                elif rate != vad.rate:
                    raise ValueError("sample rate changed during voice input")
                if not hasattr(self.stt, "create_stream"):
                    # Copy the utterance so far only when we can submit it.
                    partial_due = (
                        accept_partials
                        and (pending is None or pending.done())
                        and time.monotonic() - last_partial >= self.partial_every_s
                    )
                    fed = False
                    for ev in vad.feed(pcm, emit_speech=partial_due):
                        if ev.kind == "start":
                            if self.early:
                                # Starts from the floor the VAD has learned, so a
                                # fan heard before the request is not taken for voice.
                                early = EarlyTranscriber(self.stt, rate, noise_db=vad.noise_db)
                            fed = True  # this chunk is the VAD's pre-roll, not the pause
                            accept_partials = True
                            last_partial = time.monotonic()
                            self._fired = False
                        elif ev.kind == "speech":
                            if early is not None and not fed:
                                early.feed(pcm, ev.pcm)
                                fed = True
                            last_partial = time.monotonic()
                            pending_fired = False
                            pending = asyncio.create_task(partial(ev.pcm, rate))
                        elif ev.kind == "end":
                            if early is not None and not fed:
                                early.feed(pcm, ev.pcm)
                                fed = True
                            await finish_utterance(ev.pcm, rate)
                    if early is not None and not fed:
                        # No speech snapshot this chunk (none is copied between
                        # partials): the early run copies the utterance only when
                        # it starts.
                        early.feed(pcm, vad.utterance)
                    continue
                max_bytes = int(vad.rate * 2 * vad.max_utterance_s)
                # VAD's pre-roll is ten chunks. Bound each chunk as well as
                # active audio so a file-sized input cannot defeat its cap.
                offset = 0
                while offset < len(pcm):
                    room = max_bytes - active_bytes if active else max_bytes
                    size = min(len(pcm) - offset, max(2, max_bytes // 20 * 2), room)
                    piece = pcm[offset : offset + size]
                    offset += size
                    if not active:
                        pre = (pre + [piece])[-10:]
                    for ev in vad.feed(piece):
                        if ev.kind == "start":
                            accept_partials = True
                            last_partial = time.monotonic()
                            self._fired = False
                            opening = b"".join(pre)
                            active, active_bytes = True, len(opening)
                            recording = (
                                Recording(self.stt, rate, max_bytes=max_bytes)
                                if hasattr(self.stt, "create_stream")
                                else None
                            )
                            stream_fed = 0
                            if recording is not None:
                                recording.push(opening)
                                stream_fed = len(opening)
                        elif ev.kind == "speech":
                            active_bytes = len(ev.pcm)
                            if recording is not None:
                                new_audio = ev.pcm[stream_fed:]
                                if new_audio:
                                    recording.push(new_audio)
                                    stream_fed = len(ev.pcm)
                            if time.monotonic() - last_partial >= self.partial_every_s and (
                                pending is None or pending.done()
                            ):
                                last_partial = time.monotonic()
                                pending_fired = False
                                pending = asyncio.create_task(partial(ev.pcm, rate))
                        elif ev.kind == "end":
                            await finish_utterance(ev.pcm, rate)
                            active, active_bytes, pre = False, 0, []
                    if active and active_bytes >= max_bytes:
                        for ev in vad.flush():
                            await finish_utterance(ev.pcm, rate)
                        vad = EnergyVAD(rate=rate)
                        active, active_bytes, pre = False, 0, []
            if vad is not None:
                for ev in vad.flush():
                    await finish_utterance(ev.pcm, rate)
            if pending is not None:
                await pending
            if callbacks:
                await asyncio.gather(*tuple(callbacks), return_exceptions=True)
            return self.events
        finally:
            accept_partials = False
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            if early is not None:
                early.cancel()
            for callback in callbacks:
                if not callback.done():
                    callback.cancel()
            if callbacks:
                await asyncio.gather(*tuple(callbacks), return_exceptions=True)
            if recording is not None:
                await recording.close()

    async def _final(self, pcm: bytes, rate: int, start: float, early: EarlyTranscriber | None = None) -> None:
        t0 = time.perf_counter()
        try:
            text = await early.take() if early is not None else None
            if text is None:
                text = await self.stt.transcribe(pcm, rate)
            text = clean_transcript(text)
        except Exception as exc:
            reason = stt_failure_reason(exc)
            self.stt_failures.append(reason)
            self.events.append(VoiceEvent("stt_error", reason, time.monotonic() - start))
            return
        stt_ms = (time.perf_counter() - t0) * 1000
        await self._final_text(text, start, stt_ms)

    async def _final_text(self, text: str, start: float, stt_ms: float) -> None:
        if not text:
            return
        fired = self._fired
        p, dms = (1.0, 0.0) if fired else await self._addressed(text)
        # p is None only when a configured decider failed or gave no answer:
        # fail closed, so speech nobody judged as addressed never starts a task.
        if p is None:
            self.had_final_decision_failure = True
        kind = "final" if (p is not None and p >= 0.5) else "ignored"
        self.events.append(VoiceEvent(kind, text, time.monotonic() - start, p, stt_ms, dms))
        if kind == "final":
            if not self._fired:
                self._fired = True
                await self._emit(self.on_intent, text)
            await self._emit(self.on_final, text)
