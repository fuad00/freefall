"""DeixisPointer: fast local screen-grounding pointer lane backed by Deixis-0.8B / Deixis-4B."""
from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Awaitable, Callable

import httpx

from .dexter import PointResult, PointerError

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _norm_to_px(v: float, size: int) -> int:
    return max(0, min(size - 1, int(round(max(0.0, min(999.0, float(v))) / 1000.0 * size))))


class DeixisPointer:
    """One-shot fast visual grounder via an OpenAI-compatible Deixis llama-server."""

    def __init__(self, base_url: str, *, model: str = "Deixis-0.8B", api_key: str | None = None,
                 max_seconds: float = 10.0, guard: Callable[[bytes], None] | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or "local"
        self.max_seconds = max_seconds
        self.guard = guard
        self.name = f"deixis:{self.base_url}"
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.max_seconds,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            )
        return self._client

    async def resolve_line(self, instruction: str, frame, *, space: str = "norm1000") -> str | None:
        """One-shot Deixis grounding returning command text (or None on not_found/error)."""
        if frame is None or not getattr(frame, "jpeg", None):
            return None
        if self.guard is not None:
            self.guard(frame.jpeg)
        b64 = base64.b64encode(frame.jpeg).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise GUI grounding model. Given a screenshot and instruction, "
                        "output ONLY a single JSON object on a 0-1000 grid: "
                        '{"x": int, "y": int} for a click, '
                        '{"start": {"x": int, "y": int}, "end": {"x": int, "y": int}} for a drag, '
                        'or {"not_found": true} if absent.'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": instruction},
                    ],
                },
            ],
            "max_tokens": 48,
            "temperature": 0.0,
        }
        try:
            resp = await self._http().post(f"{self.base_url}/chat/completions", json=payload)
            resp.raise_for_status()
            body = resp.json()
        except Exception:
            return None
        raw = ((body.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        m = _JSON_RE.search(raw)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
        if obj.get("not_found"):
            return None
        w, h = frame.width, frame.height
        def _coord(val: float, size: int) -> int:
            if space == "norm1000":
                return max(0, min(999, int(round(float(val)))))
            return _norm_to_px(val, size)
        if "box" in obj and isinstance(obj["box"], list) and len(obj["box"]) == 4:
            x1, y1, x2, y2 = obj["box"]
            return f'click {_coord((x1 + x2) / 2, w)} {_coord((y1 + y2) / 2, h)} left\ndone "clicked"\n'
        if "x" in obj and "y" in obj:
            low = instruction.lower()
            if "double" in low:
                return f'double {_coord(obj["x"], w)} {_coord(obj["y"], h)}\ndone "double-clicked"\n'
            btn = "right" if "right click" in low or "right-click" in low else "left"
            return f'click {_coord(obj["x"], w)} {_coord(obj["y"], h)} {btn}\ndone "clicked"\n'
        return None

    async def point(
        self,
        instruction: str,
        *,
        frames,
        dispatch: Callable[[str], Awaitable[bool]],
        should_stop: Callable[[], bool] = lambda: False,
    ) -> PointResult:
        if should_stop():
            return PointResult(status="stopped")
        frame = frames.newest() if hasattr(frames, "newest") else frames
        if frame is None or not getattr(frame, "jpeg", None):
            return PointResult(status="error", detail="no frame available")
        if self.guard is not None:
            self.guard(frame.jpeg)

        t0 = time.perf_counter()
        b64 = base64.b64encode(frame.jpeg).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise GUI grounding model. Given a screenshot and instruction, "
                        "output ONLY a single JSON object on a 0-1000 grid: "
                        '{"x": int, "y": int} for a click, '
                        '{"start": {"x": int, "y": int}, "end": {"x": int, "y": int}} for a drag, '
                        'or {"not_found": true} if absent.'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": instruction},
                    ],
                },
            ],
            "max_tokens": 48,
            "temperature": 0.0,
        }
        try:
            resp = await self._http().post(f"{self.base_url}/chat/completions", json=payload)
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:
            return PointResult(status="error", detail=f"deixis request failed: {exc}")

        step_ms = (time.perf_counter() - t0) * 1000.0
        raw = ((body.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        m = _JSON_RE.search(raw)
        if not m:
            return PointResult(status="error", detail=f"unparseable deixis reply: {raw[:120]}", steps=1, step_ms=[step_ms])
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return PointResult(status="error", detail=f"invalid JSON from deixis: {raw[:120]}", steps=1, step_ms=[step_ms])

        if obj.get("not_found"):
            return PointResult(status="impossible", detail="target not found on screen", steps=1, step_ms=[step_ms])

        w, h = frame.width, frame.height
        line: str | None = None
        if "start" in obj and "end" in obj:
            s, e = obj["start"], obj["end"]
            line = f"drag {_norm_to_px(s['x'], w)} {_norm_to_px(s['y'], h)} {_norm_to_px(e['x'], w)} {_norm_to_px(e['y'], h)}"
        elif "box" in obj and isinstance(obj["box"], list) and len(obj["box"]) == 4:
            x1, y1, x2, y2 = obj["box"]
            line = f"click {_norm_to_px((x1 + x2) / 2, w)} {_norm_to_px((y1 + y2) / 2, h)} left"
        elif "x" in obj and "y" in obj:
            low = instruction.lower()
            verb = "double" if "double" in low else "click"
            if verb == "double":
                line = f"double {_norm_to_px(obj['x'], w)} {_norm_to_px(obj['y'], h)}"
            else:
                btn = "right" if "right click" in low or "right-click" in low else "left"
                line = f"click {_norm_to_px(obj['x'], w)} {_norm_to_px(obj['y'], h)} {btn}"

        if not line:
            return PointResult(status="error", detail=f"unexpected deixis JSON: {obj}", steps=1, step_ms=[step_ms])

        if should_stop():
            return PointResult(status="stopped", steps=1, step_ms=[step_ms])
        ok = await dispatch(line)
        return PointResult(
            status="done" if ok else "stopped",
            steps=1,
            step_ms=[step_ms],
            first_press_ms=step_ms,
            lines=[line],
        )
