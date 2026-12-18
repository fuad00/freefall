"""Local bilingual GigaAM v4 RNN-T. No model downloads or network fallback."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from importlib.util import find_spec
from pathlib import Path

FILES = {
    "encoder": "encoder.int8.onnx",
    "decoder": "decoder.onnx",
    "joiner": "joiner.onnx",
    "tokens": "tokens.txt",
}


class GigaAM:
    name = "gigaam:v4"

    def __init__(self) -> None:
        self.last_ms = 0.0
        if find_spec("sherpa_onnx") is None or find_spec("numpy") is None:
            raise RuntimeError("install Freefall with the [gigaam] extra")
        root = Path(os.environ.get("FREEFALL_GIGAAM_DIR", "~/.cache/freefall/gigaam-v4")).expanduser()
        for filename in FILES.values():
            if not (root / filename).is_file():
                raise RuntimeError(f"missing GigaAM v4 {filename}; check FREEFALL_GIGAAM_DIR")
        self._paths = {key: str(root / name) for key, name in FILES.items()}
        self._recognizer = None
        # Cancelling a partial's asyncio task does not stop its native worker.
        # Keep the lock in the worker until inference actually returns.
        self._lock = threading.Lock()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if rate <= 0 or len(pcm) % 2:
            raise ValueError("expected mono PCM16 and a positive sample rate")
        if not pcm:
            return ""
        t0 = time.perf_counter()
        text = await asyncio.to_thread(self._decode, pcm, rate)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text

    def _decode(self, pcm: bytes, rate: int) -> str:
        import numpy as np
        import sherpa_onnx

        with self._lock:
            if self._recognizer is None:
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
                    **self._paths,
                    model_type="nemo_transducer",
                    sample_rate=16000,
                    feature_dim=64,
                    num_threads=4,
                )
            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
            samples *= 1.0 / 32768
            stream = self._recognizer.create_stream()
            # sherpa resamples the client's 24 kHz input to the model's 16 kHz.
            stream.accept_waveform(rate, samples)
            self._recognizer.decode_stream(stream)
            return stream.result.text.strip()
