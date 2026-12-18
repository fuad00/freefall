"""Resident Deixis 4B over a private Unix socket."""
import asyncio
import base64
import io
import json
import re
import sys
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image, ImageChops

from .dexter import PointerError, PointResult


def local_files():
    root = Path.home() / "Library/Application Support/Freefall/Deixis"
    files = root / "runtime/llama-server", root / "Deixis-4B-Q8_0.gguf", root / "mmproj-Deixis-4B-F16.gguf"
    for path in files:
        if not path.is_file():
            raise PointerError(f"Missing Deixis 4B file: {path.name}")
    return files


class Resident:
    """One serialized local model per brain, including across session reconnects."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.proc = None
        self.client = None

    async def close(self):
        if self.proc is not None:
            self.proc.stdin.close()
            await self.proc.wait()
            self.proc = None
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def ready(self):
        if self.proc is not None and self.proc.returncode is None and self.client is not None:
            return
        await self.close()
        binary, model, projector = local_files()
        start = time.monotonic()
        # Short path for macOS sun_path. The supervisor owns cleanup.
        directory = tempfile.mkdtemp(prefix="ff-point-", dir="/tmp")
        socket = str(Path(directory) / "model.sock")
        try:
            self.proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", str(Path(__file__).with_name("_resident.py")), directory,
                str(binary), "--host", socket, "-m", str(model), "--mmproj", str(projector),
                "-c", "4096", "-np", "1", "--no-webui", "--no-slots", "--no-cache-prompt",
                "--cache-ram", "0", "--log-disable",
                env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TMPDIR": tempfile.gettempdir()},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
            )
        except BaseException:
            Path(directory).rmdir()
            raise
        client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket), base_url="http://localhost", trust_env=False, timeout=None
        )
        try:
            while self.proc.returncode is None:
                try:
                    if (await client.get("/health")).status_code == 200:
                        self.client = client
                        print(f"Deixis 4B ready in {(time.monotonic()-start)*1000:.0f}ms", file=sys.stderr, flush=True)
                        return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(.08)
            raise PointerError("local Deixis exited during startup")
        except BaseException:
            await client.aclose()
            await self.close()
            raise

    async def infer(self, prompt, jpeg):
        async with self.lock:
            await self.ready()
            content = [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
                {"type": "text", "text": prompt},
            ]
            try:
                response = await self.client.post("/v1/chat/completions", json={
                    "messages": [{"role": "user", "content": content}], "temperature": 0, "max_tokens": 64,
                    "chat_template_kwargs": {"enable_thinking": False},
                })
                response.raise_for_status()
                reply = response.json()["choices"][0]["message"]["content"]
                if not isinstance(reply, str):
                    raise ValueError
            except httpx.TransportError as exc:
                await self.close()
                raise PointerError("lost local Deixis connection") from exc
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                raise PointerError("local Deixis inference failed") from exc
            return _local_reply(reply.encode())


resident = Resident()


async def warmup(timeout):
    try:
        async with asyncio.timeout(timeout):
            async with resident.lock:
                await resident.ready()
    except (PointerError, OSError, TimeoutError) as exc:
        print(f"Deixis 4B preload failed: {exc!s}", file=sys.stderr, flush=True)


async def local_click(instruction, jpeg, timeout):
    if re.match(r"(?i)^(drag|scroll|move)\b", instruction.strip()):
        raise PointerError("local Deixis supports clicks only")
    prompt = (
        "Localize an element on the GUI image according to the provided target and output "
        'a click position. Output only JSON {"x": integer, "y": integer} on a 0 to 1000 grid '
        'or {"not_found": true} if missing. Your target is: ' + instruction
    )
    async with asyncio.timeout(timeout):
        return await resident.infer(prompt, jpeg)


def _local_reply(out: bytes) -> dict:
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
    return obj


def same_target(frame, latest, x, y):
    if latest is None or (frame.width, frame.height, frame.display) != (latest.width, latest.height, latest.display):
        return False
    if latest.jpeg == frame.jpeg:
        return True
    # Ignore unrelated animations elsewhere, but refuse a changed click region.
    box = (max(0, x - 36), max(0, y - 16), min(frame.width, x + 36), min(frame.height, y + 16))
    def crop(f):
        with Image.open(io.BytesIO(f.jpeg)) as im:
            return im.crop(box).convert("RGB")
    diff = ImageChops.difference(crop(frame), crop(latest))
    return all(sum(channel.histogram()[25:]) < diff.width * diff.height * .025 for channel in diff.split())


class DeixisPointer:
    name = "deixis:local"

    def __init__(self, timeout, guard):
        self.timeout = timeout
        self.guard = guard

    async def point(self, instruction, *, frames, dispatch, stop_after_press=False, should_stop=lambda: False):
        frame = frames.newest()
        if should_stop() or frame is None:
            return PointResult(status="stopped")
        if self.guard:
            self.guard(frame.jpeg)
        start = time.monotonic()
        try:
            obj = await local_click(instruction, frame.jpeg, self.timeout)
        except (PointerError, OSError, TimeoutError) as exc:
            print(f"Deixis 4B: {exc!s}", file=sys.stderr, flush=True)
            return PointResult(status="error", detail=str(exc) or "local pointer timeout")
        ms = (time.monotonic() - start) * 1000
        if obj.get("not_found"):
            return PointResult(status="impossible", detail="target not visible")
        x = min(frame.width - 1, round(obj["x"] * frame.width / 1000))
        y = min(frame.height - 1, round(obj["y"] * frame.height / 1000))
        if should_stop():
            return PointResult(status="stopped")
        if not same_target(frame, frames.newest(), x, y):
            print("Deixis 4B: target changed", file=sys.stderr, flush=True)
            return PointResult(status="error", detail="target changed during grounding")
        action = instruction.lower().strip()
        button = "right" if action.startswith(("right click", "right-click")) else "left"
        line = f"double {x} {y}" if action.startswith("double") else f"click {x} {y} {button}"
        print(f"Deixis 4B: {ms:.0f}ms {frame.width}x{frame.height} -> {line}", file=sys.stderr, flush=True)
        ok = await dispatch(line)
        return PointResult(status="done" if ok else "stopped", steps=1, step_ms=[ms], lines=[line])
