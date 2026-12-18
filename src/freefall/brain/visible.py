"""Route a named screen control without exporting the frontmost AX tree."""
import asyncio
import re
import sys
import time
import unicodedata

from ..ocr import match_label, read_labels, same_screen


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
            async with asyncio.timeout(.65):
                rows = await query()
                if not rows:
                    # The command box may still be resigning focus.
                    await asyncio.sleep(.26)
                    rows = await query()
                return rows
        except Exception:
            return []

    t = time.monotonic()
    try:
        async with asyncio.timeout(.8):
            labels, elements = await asyncio.gather(asyncio.to_thread(read_labels, frame), ax())
    except TimeoutError:
        return {}
    table = candidates(task, labels, elements)
    if not table:
        table = candidates(task, await asyncio.to_thread(enlarged_labels, frame), elements)
    print(f"Vision {len(labels)} AX {len(elements or [])} matched {len(table)} "
          f"in {(time.monotonic()-t)*1000:.0f}ms", file=sys.stderr, flush=True)
    return table

def enlarged_labels(frame):
    from dataclasses import replace
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(frame.jpeg)) as image:
        if image.width > 1600:
            return []
        data = BytesIO()
        image.resize((image.width * 2, image.height * 2), Image.Resampling.LANCZOS).save(data, "JPEG", quality=95)
    return read_labels(replace(frame, jpeg=data.getvalue()))


def still_visible(frame, latest, label):
    """Ignore animation outside the control, never a changed display, hold or label."""
    from ..point.deixis import same_target

    if same_screen(frame, latest):
        return True
    if latest is None or any(frame.meta.get(k) != latest.meta.get(k) for k in ("display", "hold_generation")):
        return False
    return same_target(frame, latest, label.x, label.y)


async def revalidate(frame, latest, label):
    if still_visible(frame, latest, label):
        return True
    if (latest is None or frame.display != latest.display
            or (frame.width, frame.height) != (latest.width, latest.height)
            or any(frame.meta.get(k) != latest.meta.get(k) for k in ("display", "hold_generation"))):
        return False
    labels = await asyncio.to_thread(read_labels, latest)
    if not any(key(l.text) == key(label.text) for l in labels):
        labels = await asyncio.to_thread(enlarged_labels, latest)
    hit = match_label(label.text, labels)
    return hit is not None and abs(hit.x - label.x) <= 3 and abs(hit.y - label.y) <= 3
