"""One local Deixis 4B call per target. No network or persistent screenshot."""
import asyncio
import io
import json
import re
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageChops

from .dexter import PointerError, PointResult


def local_files():
    root = Path.home() / "Library/Application Support/Freefall/Deixis"
    files = root / "runtime/llama-mtmd-cli", root / "Deixis-4B-Q8_0.gguf", root / "mmproj-Deixis-4B-F16.gguf"
    for path in files:
        if not path.is_file():
            raise PointerError(f"Missing Deixis 4B file: {path.name}")
    return files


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
