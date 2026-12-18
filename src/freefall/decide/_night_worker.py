"""Run the upstream NightWatch package in its own Python environment, offline."""
import json
import sys
from pathlib import Path

root = Path.home() / "Library/Application Support/Freefall/NightWatch"
sys.path.insert(0, str(root))
from d3_server import D3, Decider

model = D3.from_pretrained(str(root), device="mps")
engine = Decider(model)
if "image" not in engine.modalities():
    raise RuntimeError("NightWatch vision unavailable")
print("ready", flush=True)
for line in sys.stdin.buffer:
    try:
        print(json.dumps(engine.answer(json.loads(line))), flush=True)
    except Exception:
        print("{}", flush=True)
