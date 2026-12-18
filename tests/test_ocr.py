"""Offline coverage for the local text fallback and its Live click path."""

import asyncio
import sys
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw, ImageFont

from freefall.live import Resolver
from freefall.ocr import Label, VisionText, match_label, read_labels
from freefall.safety.gate import SafetyGate
from freefall.types import Frame
from test_live import local_session, next_of

EXPORT = Label("Export", 30, 40, 1.0)


def test_only_a_unique_confident_whole_label_matches():
    assert match_label("the EXPORT button", [EXPORT]) == EXPORT
    assert match_label("Export", [replace(EXPORT, text="Export results")]) is None
    assert match_label("Export", [replace(EXPORT, text="Exportl")]) is None
    assert match_label("Export", [replace(EXPORT, confidence=0.4)]) is None
    assert match_label("Export", [EXPORT, replace(EXPORT, x=90, confidence=0.4)]) is None


def test_vision_reads_repeated_screen_only_once(monkeypatch):
    read = Mock(return_value=[EXPORT])
    monkeypatch.setattr("freefall.ocr.read_labels", read)

    async def run():
        image = Frame(b"pixels", 100, 100, 0)
        text = VisionText()
        assert await text.find("Export", image) == EXPORT
        assert await text.find("the Export button", replace(image, seq=2)) == EXPORT
        read.assert_called_once()
        assert await text.find("Export", replace(image, jpeg=b"other pixels")) == EXPORT
        assert read.call_count == 2

    asyncio.run(run())


def test_vision_timeout_preserves_fallback(monkeypatch):
    monkeypatch.setattr("freefall.ocr.READ_TIMEOUT", 0)

    async def run():
        image = Frame(b"pixels", 100, 100, 0)
        grounder = Mock(name="vision model", locate=AsyncMock(return_value=(15, 16)))
        resolver = Resolver(None, grounder, lambda: image, text=VisionText())
        found = await resolver.find("Export")
        assert found is not None and (found.x, found.y) == (15, 16)
        grounder.locate.assert_awaited_once_with("Export", image)

    asyncio.run(run())


def test_accessibility_wins_and_ocr_uses_current_frame(monkeypatch):
    read = Mock(return_value=[EXPORT])
    monkeypatch.setattr("freefall.ocr.read_labels", read)

    async def run():
        image = Frame(b"pixels", 100, 100, 0)
        grounder = Mock(locate=AsyncMock(return_value=(15, 16)))
        ax = AsyncMock(return_value=[dict(title="Export", role="AXButton", x=10, y=20, w=10, h=10)])
        current = image
        resolver = Resolver(ax, grounder, lambda: current, text=VisionText())

        found = await resolver.find("Export", wait_s=0)
        assert found is not None and found.via == "ax" and (found.x, found.y) == (15, 25)
        read.assert_not_called()

        ax.return_value = None
        found = await resolver.find("Export", wait_s=0)
        assert found is not None and found.via == "ocr" and (found.x, found.y) == (30, 40)
        grounder.locate.assert_not_awaited()

        current = replace(image, jpeg=b"new pixels")

        async def changed_while_reading(target, frame):
            nonlocal current
            current = replace(image, jpeg=b"newer pixels")
            return EXPORT

        resolver.text.find = changed_while_reading
        found = await resolver.find("Export", wait_s=0)
        assert found is not None and found.via != "ocr"
        grounder.locate.assert_awaited_once_with("Export", current)

    asyncio.run(run())


@pytest.mark.parametrize("screen_change", ["none", "inline", "after_find", "during_confirmation"])
def test_live_ocr_refs_use_the_safety_gate_and_refuse_moved_targets(monkeypatch, screen_change):
    async def run():
        s, _ = local_session()
        s.local, s.target_app, s.capture_mode = False, "FixtureApp", "app"
        s.modes, s.mode = {"dry-run", "background"}, "background"
        sent = asyncio.Queue()

        async def emit(kind, **data):
            sent.put_nowait((kind, data))

        s.emit = emit
        monkeypatch.setattr("freefall.server.dispatch.SCRIPTED_VENDORS", set())
        monkeypatch.setattr(SafetyGate, "risk", AsyncMock(return_value=(0.01, 0, "test")))
        s.capabilities.discard("ax.query")
        s.cfg.decider = "local"
        image = s.ring.newest()
        label = replace(EXPORT, text="Send")
        monkeypatch.setattr("freefall.ocr.read_labels", lambda _: [label])
        await s.live_start()
        agent = s.live
        agent.resolver.text = VisionText()  # Fake Vision on every platform.
        try:
            async with asyncio.timeout(3):
                found = await agent.tool_find("the Send button")
                assert found["via"] == "ocr"
                assert not (await agent.tool_act(["click 30 40"]))["ok"]
                if screen_change == "after_find":
                    s.ring.push(replace(image, meta={"display": 1}))
                    result = await agent.tool_act([f"click @{found['ref']}"])
                    assert not result["ok"] and "screen changed" in result["error"]
                    assert not s.acted
                    return

                line = 'click @"the Send button"' if screen_change == "inline" else f"click @{found['ref']}"
                action = asyncio.create_task(agent.tool_act([line]))
                ask = await next_of(sent, "confirm.request")
                assert "Send" in ask["summary"]
                if screen_change == "during_confirmation":
                    s.ring.push(replace(image, meta={"display": 1}))
                s.resolve(ask["confirm_id"], True)
                if screen_change in ("none", "inline"):
                    posted = await next_of(sent, "computer.commands")
                    cmd = posted["cmds"][0]
                    assert cmd["line"] == "click 30 40"
                    s.resolve(cmd["cmd_id"], {"ok": True})
                    assert (await action)["ok"]
                else:
                    result = await action
                    assert not result["ok"] and "stale_target" in result["error"]
                    assert not s.acted
                    assert all(kind != "computer.commands" for kind, _ in list(sent._queue))
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple Vision")
def test_apple_vision_finds_the_right_rendered_label():
    pytest.importorskip("Vision")
    image = Image.new("RGB", (800, 400), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 30)
    draw.text((480, 60), "Export", fill="black", font=font)
    draw.text((40, 230), "Export results", fill="black", font=font)
    buffer = BytesIO()
    image.save(buffer, "JPEG")
    frame = Frame(buffer.getvalue(), image.width, image.height, 0)
    hit = match_label("the Export button", read_labels(frame))
    assert hit is not None and 480 < hit.x < 590 and 60 < hit.y < 100


def test_visible_router_requires_complete_unique_labels():
    from freefall.brain.visible import candidates
    from freefall.ocr import Label

    item = Label("Print", 49, 46, .93)
    tree = [{"title": "Print", "x": 40, "y": 40, "w": 20, "h": 15, "role": "AXButton", "value": "private"}]
    result = candidates("Click Print", [item], tree)
    assert result[1]["role"] == "AXButton" and "private" not in str(result)
    assert not candidates("Click Printer", [item], tree)
    assert not candidates("Click Print", [item, Label("Print", 51, 70, .5)], tree)
    assert not candidates("Click Print", [], tree)
