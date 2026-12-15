"""Offline Drive comparison. From the checkout, run with PYTHONPATH=src:tests.

Use the same probe against another checkout by setting PYTHONPATH to its src
and tests directories. The fake planner and DryRunBackend never touch the OS.
"""

import asyncio
from collections import Counter
from io import BytesIO

from PIL import Image
from test_brain import make

from freefall.commands import parse_line
from freefall.decide.local import LocalDecider
from freefall.server.dispatch import stale
from freefall.types import Frame


def frame(color):
    buf = BytesIO()
    Image.new("RGB", (80, 60), color).save(buf, format="JPEG")
    return Frame(buf.getvalue(), 80, 60, 0)


def main():
    cases = {
        "same return across turns": "press return\n",
        "three returns in one answer": "press return\n" * 3 + 'done "ok"\n',
        "unverified text": 'type "привет"\ndone "ok"\n',
        "out-of-frame click": 'click 9999 9999\ntype "привет"\npress return\ndone "ok"\n',
    }
    for name, script in cases.items():
        brain, _, backend, _ = make(
            script, decider=LocalDecider(), dry_run=False, app_response_timeout_s=0.01, max_turns=6
        )
        result = asyncio.run(brain.run("test"))
        events = Counter(e.kind for e in backend.posted if e.kind not in {"key_up", "mouse_up"})
        print(name, result.status, result.turns, dict(events))
    for color in [(250, 250, 250), "red"]:
        rejected = stale(parse_line("click 15 15"), frame("white"), frame(color), 2)
        print("stale", color, rejected)


if __name__ == "__main__":
    main()
