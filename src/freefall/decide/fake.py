"""Scripted decider for tests: answers come from a dict, calls are recorded."""

from __future__ import annotations

import asyncio
from typing import Any, Sequence

from ..types import Frame
from .base import Answer, Question


class FakeDecider:
    name = "fake"

    def __init__(self, answers: dict[str, Any] | None = None, delay_s: float = 0.0):
        # name -> probability (predicate) | choice str (choice) | score float (score)
        self.answers = answers or {}
        self.delay_s = delay_s
        self.calls: list[dict[str, Any]] = []

    async def decide(
        self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = (), state: dict | None = None
    ) -> list[Answer]:
        self.calls.append({"questions": [q.name for q in questions], "text": text, "images": len(images)})
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        out = []
        for q in questions:
            v = self.answers.get(q.name)
            a = Answer(q.name, q.kind, backend=self.name)
            if isinstance(v, dict):
                # Structured form, e.g. {"choice": "a", "confidence": 0.4} or
                # {"probability": 0.9} or {"score": 2, "confidence": 0.8}.
                if q.kind == "predicate":
                    val = v.get("probability", v.get("value"))
                    a.probability = 0.5 if val is None else float(val)
                elif q.kind == "choice":
                    a.choice = v.get("choice", v.get("value"))
                    if a.choice is None:
                        a.choice = (q.options or [None])[0]
                    if isinstance(v.get("probabilities"), dict):
                        a.probabilities = {str(k): float(x) for k, x in v["probabilities"].items()}
                else:
                    a.score = float(v.get("score", v.get("value", 0.0)))
                if v.get("confidence") is not None:
                    a.confidence = float(v["confidence"])
            elif q.kind == "predicate":
                a.probability = 0.5 if v is None else float(v)
            elif q.kind == "choice":
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    # A bare number is a confidence score for the first choice.
                    a.choice = (q.options or [None])[0]
                    a.confidence = float(v)
                else:
                    a.choice = v if v is not None else (q.options or [None])[0]
            else:
                a.score = 0.0 if v is None else float(v)
            out.append(a)
        return out


def create(spec_rest: str, config) -> FakeDecider:
    """Offline benchmarks can set FREEFALL_FAKE_ANSWERS (JSON, question
    name -> answer) and FREEFALL_FAKE_DECIDE_MS (simulated latency)."""
    import json
    import os

    answers = json.loads(os.environ.get("FREEFALL_FAKE_ANSWERS") or "{}")
    delay = float(os.environ.get("FREEFALL_FAKE_DECIDE_MS") or 0) / 1000
    return FakeDecider(answers, delay_s=delay)
