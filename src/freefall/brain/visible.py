"""Route a named screen control without exporting the frontmost AX tree."""
import asyncio
import re
import sys
import time
import unicodedata

from ..ocr import match_label, read_labels


def key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("‐", "-").split())


def candidates(task, labels, elements):
    task = key(task)
    matches = {}
    for label in labels:
        name = key(label.text)
        if not 2 <= len(name) <= 70 or not re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", task):
            continue
        if match_label(label.text, labels) != label or name in matches:
            continue
        # Keep only exact, visible matches. AX values, identifiers, unrelated
        # labels and text outside the capture never enter the router prompt.
        role = "visible label"
        for el in elements or ():
            if not any(key(str(el.get(k) or "")) == name for k in ("title", "label", "value")):
                continue
            x, y, w, h = (el.get(k) for k in ("x", "y", "w", "h"))
            if not all(isinstance(v, (int, float)) for v in (x, y, w, h)):
                continue
            if x <= label.x <= x+w and y <= label.y <= y+h:
                role = el.get("role", "")
                if not re.fullmatch("AX[A-Za-z]+", role or ""):
                    role = "visible label"
                break
        matches[name] = {"title": label.text, "role": role, "hit": label}
    return dict(enumerate(matches.values(), 1))


async def screen_table(task, frame, query):
    async def ax():
        try:
            async with asyncio.timeout(.35):
                return await query()
        except Exception:
            return []

    t = time.monotonic()
    try:
        async with asyncio.timeout(.8):
            labels, elements = await asyncio.gather(asyncio.to_thread(read_labels, frame), ax())
    except TimeoutError:
        return {}
    table = candidates(task, labels, elements)
    print(f"Vision {len(labels)} AX {len(elements or [])} matched {len(table)} "
          f"in {(time.monotonic()-t)*1000:.0f}ms", file=sys.stderr, flush=True)
    return table
