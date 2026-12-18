"""A private, app-lifetime pipe to NightWatch. No listening port."""
import asyncio
import json
import sys
from pathlib import Path

from .nightwatch import NightWatchDecider


class Watcher(NightWatchDecider):
    def __init__(self):
        super().__init__()
        self.proc = None
        self.lock = asyncio.Lock()
        self.ready = False

    async def start(self):
        async with self.lock:
            root = Path.home() / "Library/Application Support/Freefall/NightWatch"
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    str(root / ".venv/bin/python"), "-I", "-B", str(Path(__file__).with_name("_night_worker.py")),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "HF_HUB_OFFLINE": "1",
                         "PYTORCH_ENABLE_MPS_FALLBACK": "1", "HF_HUB_DISABLE_PROGRESS_BARS": "1"},
                )
                async with asyncio.timeout(45):
                    self.ready = (await self.proc.stdout.readline()).strip() == b"ready"
            except (OSError, TimeoutError):
                self.ready = False
            print(f"NightWatch vision ready={self.ready}", file=sys.stderr, flush=True)

    async def close(self):
        self.ready = False
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                async with asyncio.timeout(2):
                    await self.proc.wait()
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()

    async def request(self, body):
        async with self.lock:
            if not self.ready:
                raise RuntimeError("NightWatch unavailable")
            try:
                self.proc.stdin.write(json.dumps(body).encode() + b"\n")
                await self.proc.stdin.drain()
                return json.loads(await self.proc.stdout.readline())
            except BaseException:
                # Never attach a late answer to the next task.
                await self.close()
                raise


watcher = Watcher()
