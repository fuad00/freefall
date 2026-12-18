"""Read exact screen labels locally with Apple Vision."""

from __future__ import annotations

import asyncio
import unicodedata
from dataclasses import dataclass

from .types import Frame

MIN_CONFIDENCE = 0.8
READ_TIMEOUT = 0.3
ROLE_SUFFIXES = (" button", " field", " link", " tab", " menu item")


@dataclass(frozen=True)
class Label:
    text: str
    x: int
    y: int
    confidence: float


def _name(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def match_label(target: str, labels: list[Label]) -> Label | None:
    """Match a complete line. Even a low-confidence duplicate makes it ambiguous."""
    name = _name(target)
    stripped = name.removeprefix("the ")
    for suffix in ROLE_SUFFIXES:
        if stripped.endswith(suffix):
            stripped = stripped.removesuffix(suffix)
            break
    names = {name, stripped} - {""}
    hits = [label for label in labels if _name(label.text) in names]
    return hits[0] if len(hits) == 1 and hits[0].confidence >= MIN_CONFIDENCE else None


def same_screen(frame: Frame | None, latest: Frame | None) -> bool:
    """A repeated capture is usable only with the same pixels and geometry."""
    if frame is None or latest is None:
        return False
    return (
        frame.width == latest.width
        and frame.height == latest.height
        and frame.display == latest.display
        and frame.meta.get("display") == latest.meta.get("display")
        and frame.meta.get("hold_generation") == latest.meta.get("hold_generation")
        and frame.jpeg == latest.jpeg
    )


def read_labels(frame: Frame) -> list[Label]:
    try:
        import Vision
        from Foundation import NSData

        data = NSData.dataWithBytes_length_(frame.jpeg, len(frame.jpeg))
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(False)
        ok, _ = handler.performRequests_error_([request], None)
        if not ok:
            return []

        labels = []
        for observation in request.results() or []:
            candidates = observation.topCandidates_(1)
            if candidates:
                candidate = candidates[0]
                (left, bottom), (width, height) = observation.boundingBox()
                x = int((left + width / 2) * frame.width)
                y = int((1 - bottom - height / 2) * frame.height)
                if 0 <= x < frame.width and 0 <= y < frame.height:
                    labels.append(Label(str(candidate.string()), x, y, float(candidate.confidence())))
        return labels
    except Exception:
        # Vision can be unavailable or fail on a frame. Keep the grounding path usable.
        return []


class VisionText:
    """Reuse a reading for repeated frames and run at most one Vision request at a time."""

    def __init__(self) -> None:
        self._frame: Frame | None = None
        self._reading: asyncio.Task[list[Label]] | None = None

    async def find(self, target: str, frame: Frame) -> Label | None:
        reading = self._reading
        if reading is None or not same_screen(self._frame, frame):
            if reading is not None and not reading.done():
                return None
            reading = self._reading = asyncio.create_task(asyncio.to_thread(read_labels, frame))
            self._frame = frame
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                return match_label(target, await asyncio.shield(reading))
        except TimeoutError:
            return None
