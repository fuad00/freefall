"""Local GigaAM v4 streaming ONNX inference, with one state per utterance.

No downloads or vendor SDK. Native work is serialized even after cancellation;
resampling preserves filter state and flushes its delayed samples at speech end.
"""

from __future__ import annotations

import asyncio
import os
import threading
from importlib.util import find_spec
from pathlib import Path


class GigaAMStream:
    name = "gigaam:v4-stream"

    def __init__(self):
        for dependency in ("numpy", "onnxruntime", "sentencepiece", "soxr"):
            if find_spec(dependency) is None:
                raise RuntimeError("GigaAM streaming needs the gigaam-stream extra: pip install '.[gigaam-stream]'")
        root = Path(os.environ.get("FREEFALL_GIGAAM_STREAM_DIR", "~/.cache/freefall/gigaam-v4-stream")).expanduser()
        self.manifest = root / "streaming.json"
        if not self.manifest.is_file():
            candidates = sorted(root.glob("v4_rnnt_[0-9]*ms.streaming.json"))
            if len(candidates) == 1:
                self.manifest = candidates[0]
            else:
                raise RuntimeError(
                    f"GigaAM streaming export is missing or ambiguous in {root}; "
                    "set FREEFALL_GIGAAM_STREAM_DIR to one fixed-context export directory"
                )
        self._model = None
        self._lock = threading.Lock()

    def create_stream(self, rate: int):
        if type(rate) is not int or not 8000 <= rate <= 192000:
            raise ValueError("GigaAM streaming takes 8–192 kHz mono PCM16")
        return Speech(self, rate)

    def _load(self):
        if self._model is None:
            from .gigaam_onnx import Model

            self._model = Model(self.manifest)
        return self._model

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        speech = self.create_stream(rate)
        try:
            return await speech.feed(pcm, final=True)
        finally:
            await speech.close()


class Speech:
    def __init__(self, owner: GigaAMStream, rate: int):
        self.owner, self.rate = owner, rate
        self.text = ""
        self._decoder = self._resampler = None
        self._closed = False
        self._async_lock = asyncio.Lock()

    async def _work(self, function, *args):
        async with self._async_lock:
            task = asyncio.create_task(asyncio.to_thread(function, *args))
            cancelled = False
            # A second cancellation must not release the lock while native code
            # still mutates this utterance. Observe its exception in either case.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except BaseException:
                    break
            if cancelled:
                task.exception() if not task.cancelled() else None
                raise asyncio.CancelledError
            return task.result()

    async def feed(self, pcm: bytes, *, final: bool = False) -> str:
        if len(pcm) % 2:
            raise ValueError("expected mono PCM16")
        return await self._work(self._feed, pcm, final)

    def _feed(self, pcm, final):
        with self.owner._lock:
            if self._closed:
                raise RuntimeError("speech stream is closed")
            try:
                import numpy as np

                if self._decoder is None:
                    self._decoder = self.owner._load().new_utterance()
                    if self.rate != 16000:
                        import soxr

                        self._resampler = soxr.ResampleStream(self.rate, 16000, 1, dtype="float32")
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                if self._resampler is not None:
                    samples = self._resampler.resample_chunk(samples, last=final)
                self.text = self._decoder.feed(samples, final=final)
                if final:
                    self._closed = True
                    self._decoder = self._resampler = None
                return self.text.strip()
            except BaseException:
                self._closed = True
                self._decoder = self._resampler = None
                raise

    async def close(self):
        await self._work(self._close)

    def _close(self):
        with self.owner._lock:
            self._closed = True
            self._decoder = self._resampler = None
