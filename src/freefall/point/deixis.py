"""DeixisPointer: fast local screen-grounding pointer lane backed by Deixis-0.8B / Deixis-4B."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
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


def local_files(root=None):
    root = root or Path.home() / "Library/Application Support/Freefall/Deixis"
    for size in ("4B", "0.8B"):
        model = root / f"Deixis-{size}-Q8_0.gguf"
        projector = root / f"mmproj-Deixis-{size}-F16.gguf"
        if model.is_file() and projector.is_file():
            return root / "runtime/llama-mtmd-cli", model, projector
    raise PointerError("No complete local Deixis model and projector pair")


async def local_click(instruction, jpeg, timeout):
    binary, model, projector = local_files()
    if re.match(r"(?i)^(drag|scroll|move)\b", instruction.strip()):
        raise PointerError("local Deixis supports clicks only")
    with tempfile.TemporaryDirectory(prefix="freefall-point-") as folder:
        image = Path(folder) / "frame.jpg"
        image.write_bytes(jpeg)
        prompt = Path(folder) / "prompt.txt"
        prompt.write_text(
            "Localize an element on the GUI image according to the provided target and output "
            'a click position. Output only JSON {"x": integer, "y": integer} on a 0 to 1000 grid '
            'or {"not_found": true} if missing. Your target is: ' + instruction
        )
        proc = await asyncio.create_subprocess_exec(
            str(binary), "-m", str(model), "--mmproj", str(projector), "-f", str(prompt),
            "--image", str(image), "-n", "64", "-c", "4096", "--temp", "0",
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TMPDIR": tempfile.gettempdir()},
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise PointerError(f"local Deixis exited with {proc.returncode}")
        return _local_reply(out)


def _local_reply(out: bytes) -> str:
    # Some llama.cpp chat templates prepend an empty reasoning block.
    # Strip that exact prefix only. Reject prose and multiple responses.
    payload = re.sub(rb"^\s*<think>\s*</think>\s*", b"", out, count=1)
    try:
        obj = json.loads(payload)
    except ValueError as exc:
        raise PointerError("invalid local Deixis response") from exc
    if not isinstance(obj, dict) or not (
        (set(obj) == {"not_found"} and obj["not_found"] is True)
        or (set(obj) == {"x", "y"} and all(type(v) is int and 0 <= v <= 1000 for v in obj.values()))
    ):
        raise PointerError("invalid local Deixis coordinates")
    return json.dumps(obj)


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
                trust_env=False, timeout=self.max_seconds,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            )
        return self._client

    async def _reply(self, instruction, frame):
        if self.base_url == "local":
            return await local_click(instruction, frame.jpeg, self.max_seconds)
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
        resp = await self._http().post(f"{self.base_url}/chat/completions", json=payload)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()

    async def resolve_line(self, instruction: str, frame, *, space: str = "norm1000") -> str | None:
        """One-shot Deixis grounding returning command text (or None on not_found/error)."""
        if frame is None or not getattr(frame, "jpeg", None):
            return None
        if self.guard is not None:
            self.guard(frame.jpeg)
        try:
            raw = await self._reply(instruction, frame)
        except Exception:
            return None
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
        stop_after_press: bool = False,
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
        try:
            raw = await self._reply(instruction, frame)
        except Exception as exc:
            return PointResult(status="error", detail=f"deixis request failed: {exc}")
        step_ms = (time.perf_counter() - t0) * 1000.0
        latest = frames.newest() if hasattr(frames, "newest") else frame
        if latest is None or latest.jpeg != frame.jpeg:
            return PointResult(status="error", detail="screen changed during grounding")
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
