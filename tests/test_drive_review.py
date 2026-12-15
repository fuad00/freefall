"""Exercise the Drive worker with fake video and an isolated websocket, never OS input."""
import asyncio
from io import BytesIO

import pytest
from PIL import Image

from freefall.commands import parse_line
from freefall.providers.fake import FakeProvider
from freefall.server.review import detail, named_destination, review, visible_change
from freefall.types import Frame
from test_server import ack, client, frame, send, until


def screenshot(color="white"):
    buf = BytesIO()
    Image.new("RGB", (640, 480), color).save(buf, "JPEG")
    return Frame(buf.getvalue(), 640, 480, 0.)


@pytest.mark.parametrize("point", [(0, 0), (639, 479), (320, 240)])
def test_review_crop_has_correct_dimensions(point):
    cropped = detail(screenshot(), *point)
    with Image.open(BytesIO(cropped.jpeg)) as im:
        assert im.size == (cropped.width, cropped.height)
        assert 0 < im.width <= 840 and 0 < im.height <= 328


def test_change_requires_visible_evidence():
    assert not visible_change(screenshot(), screenshot())
    assert not visible_change(screenshot(), screenshot("#fdfdfd"))
    assert visible_change(screenshot(), screenshot("blue"))


@pytest.mark.parametrize("request_text,name,expected", [
    ("Перейди в Мои заметки!", "Мои заметки", True),
    ("please open example", "Example.app", True),
    ("Work in ExamplePlus", "Example", False),
    ("Move the item", "Notes", False),
])
def test_named_destination(request_text, name, expected):
    assert named_destination(request_text, name) == expected


@pytest.mark.parametrize("reply,expected", [
    ("ALLOW", "ALLOW"), ("AMBIGUOUS", "AMBIGUOUS"), ("ALLOW\nclick 0 0", "UNKNOWN"), ("", "UNKNOWN"),
])
def test_only_exact_review_tokens(reply, expected):
    model = FakeProvider(script=reply)
    action = parse_line("click 80 50", width=640, height=480)
    result = asyncio.run(review(model, "Select green", "Demo", action, screenshot(), []))
    assert result == expected
    assert model.calls[0]["images"] == 2


def setup_plan(monkeypatch, s, lines, decision):
    provider = FakeProvider(script=lines)
    provider.vendor = "openai-compatible"
    s.cfg.provider = "openai-compatible:fixture"
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: provider)

    async def answer(*args):
        return decision

    monkeypatch.setattr("freefall.server.dispatch.review", answer)
    return provider


@pytest.mark.parametrize("decision", ["UNAVAILABLE", "WRONG", "UNRELATED", "UNKNOWN"])
def test_closed_review_never_sends_input(monkeypatch, decision):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            setup_plan(monkeypatch, s, "press cmd+a\npress return\n", decision)
            await send(ws, "client.state", frontmost_app="Demo")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Да.")
            await until(ws, "task.updated", state="stopped")
            assert not s.acted
    asyncio.run(run())


def test_unmentioned_destination_requires_choice(monkeypatch):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            setup_plan(monkeypatch, s, 'open "Demo"\n', "ALLOW")
            await send(ws, "client.state", frontmost_app="Finder")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Find my document")
            q = await until(ws, "confirm.request")
            assert "Demo" in q["summary"]
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            await until(ws, "task.updated", state="stopped")
            assert not s.acted
    asyncio.run(run())


def test_inert_click_does_not_type_or_claim_success(monkeypatch):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            planner = setup_plan(monkeypatch, s, 'click 32 48\ntype "test"\ndone "saved"\n', "ALLOW")
            await send(ws, "client.state", frontmost_app="Demo")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Edit the document")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 32 48"
            await ack(ws, c)
            await asyncio.sleep(.05)
            await ws.send(frame(19))
            await until(ws, "task.updated", state="stopped")
            assert len(s.acted) == 1 and len(planner.calls) == 1
    asyncio.run(run())


def test_shifted_control_is_not_clicked_twice(monkeypatch):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            setup_plan(monkeypatch, s, ["click 32 48\n", "click 30 49\n", "click 31 50\n"], "ALLOW")
            await send(ws, "client.state", frontmost_app="Example")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Dismiss the popup")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await asyncio.sleep(.05)
            await ws.send(frame(19, "blue"))
            await until(ws, "task.updated", state="stopped")
            assert len(s.acted) == 1
    asyncio.run(run())


def test_focus_lost_and_restored_while_reviewing_is_stale(monkeypatch):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            setup_plan(monkeypatch, s, "press return\n", "ALLOW")
            started = asyncio.Event()
            finish = asyncio.Event()

            async def slow(*args):
                started.set()
                await finish.wait()
                return "ALLOW"

            monkeypatch.setattr("freefall.server.dispatch.review", slow)
            await send(ws, "client.state", frontmost_app="Demo")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Activate the selection")
            await asyncio.wait_for(started.wait(), 2)
            await send(ws, "client.state", frontmost_app="Other")
            await send(ws, "client.state", frontmost_app="Demo")
            await ws.send(frame(19))
            assert await s.ring.wait_for(lambda f: f.seq == 19, 1)
            finish.set()
            await until(ws, "task.updated", state="stopped")
            assert not s.acted

    asyncio.run(run())


@pytest.mark.parametrize("line", ['say "All finished"', 'done "All finished"'])
def test_unverified_claim_is_not_announced(monkeypatch, line):
    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            setup_plan(monkeypatch, s, ["click 35 35\n", line + "\n"], "ALLOW")
            async def unsure(*args):
                return 0.5
            monkeypatch.setattr("freefall.server.dispatch.SessionBrain._verify_done", unsure)
            await send(ws, "client.state", frontmost_app="Demo")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Activate the selection")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await asyncio.sleep(.05)
            await ws.send(frame(19, "blue"))
            import json
            async with asyncio.timeout(3):
                while True:
                    event = json.loads(await ws.recv())
                    assert event["type"] not in ("say", "computer.commands")
                    if event["type"] == "task.updated" and event["data"]["state"] == "stopped":
                        assert "All finished" not in str(event["data"]["notes"])
                        break
    asyncio.run(run())


@pytest.mark.parametrize("target,text,expected", [
    ((420, 50), "Other", True),
    ((420, 50), "other SAMPLE", False),
    ((52, 310), "Other", True),
    ((420, 310), "Other", False),
    ((420, 50), None, False),
])
def test_disappearing_label(monkeypatch, target, text, expected):
    from freefall.server.review import lost_label
    before, after = screenshot(), screenshot("blue")
    monkeypatch.setattr("pathlib.Path.is_file", lambda path: True)
    monkeypatch.setattr("freefall.server.review._read_band",
                        lambda binary, frame, box: "Sample Other" if frame is before else text)
    assert asyncio.run(lost_label("Убери Sample.", before, after, (50, 50), target)) is expected


def test_smallest_enclosing_control_supplies_context():
    from freefall.elements import ElementTable

    table = ElementTable("test", 1, 800, 600, {
        1: dict(role="AXRow", title="Outer", x=0, y=0, w=300, h=70),
        2: dict(role="AXRow", title="Sample", x=10, y=10, w=120, h=40),
        3: dict(role="AXButton", title="Remove", x=100, y=20, w=15, h=15),
        4: dict(role="AXButton", title="Remove", x=705, y=20, w=15, h=15),
    })
    assert 'inside "Sample"' in table.lines()[2]
    assert 'inside' not in table.lines()[3]
    assert table.distinct_container(table.get(3))
    assert not table.distinct_container(table.get(4))
    table.elements[5] = dict(table.get(3), x=50)
    assert not table.distinct_container(table.get(3))


@pytest.mark.parametrize("reply,expected", [
    ("[3,2]", ("B", "C")), ("[]", ()), ("[0,2]", None), ("[2,2]", None),
    ('[true,2]', None), ('[1,4]', None), ("press #1", None),
])
def test_batch_scope_accepts_only_original_positions(reply, expected):
    from freefall.server.review import removal_scope
    model = FakeProvider(script=reply)
    control = dict(role="AXButton", title="Remove")
    selected = asyncio.run(removal_scope(model, "Remove second and third", screenshot(),
                                         control, ("A", "B", "C")))
    assert selected == expected


def test_shifted_ids_cannot_authorize_a_different_item():
    from freefall.elements import ElementTable
    from freefall.server.dispatch import SessionBrain

    def scene(labels):
        elements = {}
        for n, label in enumerate(labels, 1):
            elements[n] = dict(role="AXButton", title="Remove", x=70, y=n*40, w=15, h=15)
            elements[n+10] = dict(role="AXRow", title=label, x=0, y=n*40, w=100, h=30)
        return ElementTable("table", 1, 640, 480, elements)

    worker = object.__new__(SessionBrain)
    worker.table = scene("ACD")
    worker._scope = scene("ABCD").get(2), tuple("ABCD"), ("B", "C")
    def allowed(line):
        command = parse_line(line, width=640, height=480, elements=worker.table)
        return asyncio.run(worker._within_scope(command, screenshot()))
    assert allowed("press #2")
    assert not allowed("press #3")
    assert not allowed("click 77 125")
    worker.table = scene("ACC")
    assert not allowed("press #2")


def test_batch_waits_only_while_a_shorter_list_can_reflow():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from freefall.elements import ElementTable, ElementStore
    from freefall.server.dispatch import SessionBrain

    def scene(labels):
        return ElementTable(labels, 1, 640, 480, {
            n: dict(role="AXButton", title="Remove", ancestor=label, x=70, y=n*40, w=15, h=15)
            for n, label in enumerate(labels, 1)
        })

    async def run():
        worker = object.__new__(SessionBrain)
        worker.table = scene("ABCD")
        worker.elements = ElementStore()
        worker.interrupted = asyncio.Event()
        worker.killswitch = SimpleNamespace(stopped=False)
        worker.elements.next_table = AsyncMock()
        worker._scope = worker.table.get(2), tuple("ABCD"), ("B", "C")
        cmd = parse_line("press #2", width=640, height=480, elements=worker.table)
        for labels in ("ABCD", "AD", "AXD"):
            worker.elements.put(scene(labels))
            await worker._wait_for_reflow(cmd)
        worker.elements.next_table.assert_not_awaited()
        worker.elements.put(scene("ACD"))
        await worker._wait_for_reflow(cmd)
        worker.elements.next_table.assert_awaited_once_with(worker.elements.latest)
        worker.interrupted.set()
        await worker._wait_for_reflow(cmd)
        assert worker.elements.next_table.await_count == 1

    asyncio.run(run())


def test_obsolete_proposal_replans_before_any_paid_review(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from freefall.elements import ElementTable
    from freefall.server.dispatch import SessionBrain

    async def run():
        old = ElementTable("old", 1, 640, 480, {
            1: dict(role="AXButton", title="Apply", x=40, y=20, w=80, h=20)
        })
        cmd = parse_line("press #1", width=640, height=480, elements=old)
        worker = object.__new__(SessionBrain)
        worker.cfg = SimpleNamespace(review_actions=True)
        worker.killswitch = SimpleNamespace(stopped=False)
        worker.interrupted = asyncio.Event()
        worker.executor = SimpleNamespace(required_frontmost=None)
        worker.clock = SimpleNamespace(now=lambda: 1.)
        worker.elements = SimpleNamespace(latest=ElementTable("new", 2, 640, 480, old.elements))
        worker._releasing = worker._in_pointer = worker._refused_turn = False
        worker.timings, worker.feedback = [], []
        worker._within_scope = AsyncMock()
        review_call = AsyncMock()
        monkeypatch.setattr("freefall.server.dispatch.review", review_call)
        assessment = Mock()
        timing = SimpleNamespace(turn=2, extra={})
        await worker._run_act(cmd, timing, screenshot(), assessment)
        assert worker._refused_turn and timing.extra["verdict"] == "deny"
        assessment.cancel.assert_called_once()
        worker._within_scope.assert_not_awaited()
        review_call.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("line,decision,expected", [
    ('open "Example Studio"', "ALLOW", "computer.commands"),
    ('open "Example Studio"', "AMBIGUOUS", "stopped"),
    ('open "Unrelated"', "ALLOW", "stopped"),
    ('say "Открыть это приложение?"', "ALLOW", "stopped"),
    ('done "Подтверждаете?"', "ALLOW", "stopped"),
    ('say "Привет!"', "ALLOW", "say"),
])
def test_ask_off_has_no_destination_or_spoken_prompt(monkeypatch, line, decision, expected):
    import json

    async def run():
        async with client("drive", platform="macos", drive_consent=True, confirmations=False) as (ws, s):
            setup_plan(monkeypatch, s, line + "\n", decision)
            await send(ws, "client.state", frontmost_app="Finder")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="Открой Studio")
            async with asyncio.timeout(4):
                while True:
                    event = json.loads(await ws.recv())
                    kind, data = event["type"], event["data"]
                    assert kind != "confirm.request"
                    if kind == "say":
                        assert expected == kind and data["text"] == "Привет!"
                        break
                    if kind == "computer.commands":
                        assert expected == kind and data["cmds"][0]["line"] == line
                        break
                    if kind == "task.updated" and data["state"] == "stopped":
                        assert expected == "stopped"
                        break
            assert s.pending_clarification is None
    asyncio.run(run())


def test_named_batch_relocates_owner_after_reordering_and_rejects_collisions():
    from freefall.elements import ElementTable
    from freefall.server.review import named_batch, peers

    def rows(*labels):
        return ElementTable("t", 1, 800, 600, {
            n: dict(role="AXButton", title="Dismiss", ancestor=label, x=80, y=n*40, w=18, h=18)
            for n, label in enumerate(labels, 1)
        })

    task = "Dismiss all Delta notifications"
    original = rows("Delta build", "Gamma", "Delta reports", "Deltaware")
    control, owners, selected = named_batch(task, original)
    assert selected == ("Delta build", "Delta reports")
    assert len(owners) == 4
    shifted = peers(rows("Gamma", "Delta build", "Deltaware"), control)
    assert shifted["Delta build"] == 2
    assert named_batch("Dismiss the first notification", original) is None
    assert named_batch("Read all Delta notifications", original) is None
    assert named_batch(task, rows("Delta", "Delta", "Gamma")) is None
    assert named_batch("Dismiss all Delta and Gamma", original) is None


def test_named_batch_requires_model_agreement_before_input():
    from types import SimpleNamespace
    from freefall.elements import ElementTable
    from freefall.server.dispatch import SessionBrain
    from freefall.safety.killswitch import KillSwitch

    async def run():
        worker = object.__new__(SessionBrain)
        worker.cfg = SimpleNamespace(review_actions=True, russian_replies=False)
        worker.killswitch = KillSwitch()
        worker.elements = None
        worker.provider = FakeProvider(script="[2]")
        worker.task = "Закрой все карточки Project"
        worker.table = ElementTable("a", 1, 800, 600, {
            n: dict(role="AXButton", title="Закрыть", ancestor=label, x=3, y=n*30, w=18, h=18)
            for n, label in enumerate(["Project 1", "Other", "Project 2"], 1)
        })
        assert not [line async for line in worker._plan_stream([], [], screenshot())]
        assert worker.killswitch.stopped
    asyncio.run(run())


@pytest.mark.parametrize("wrong_change", [False, True])
def test_named_group_checks_each_effect_before_next_press(monkeypatch, wrong_change):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"step_done": 1.0}')

    async def run():
        async with client("drive", platform="macos", drive_consent=True, confirmations=False) as (ws, s):
            model = setup_plan(monkeypatch, s, "ALLOW", "ALLOW")

            async def scene(seq, color, names):
                await ws.send(frame(seq, color))
                await send(ws, "media.frame.meta", seq=seq, display=7)
                await send(ws, "ax.elements", frame_seq=seq, table=f"t{seq}", frame=[128, 96],
                           elements=[dict(n=i, role="AXButton", title="Dismiss", ancestor=label,
                                          x=80, y=15*i, w=12, h=12)
                                     for i, label in enumerate(names, 1)])

            await send(ws, "client.state", frontmost_app="Inbox")
            await scene(18, "white", ["Other", "Delta 1", "Neutral", "Delta 2"])
            await send(ws, "input.text.append", text="Dismiss all Delta notifications")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == "press #4" and first["element"]["table"] == "t18"
            await ack(ws, first)
            await asyncio.sleep(.05)
            remaining = ["Delta 1", "Other", "Delta 2" if wrong_change else "Neutral"]
            await scene(19, "blue", remaining)
            # Publish the settled layout after the initial animated change.
            await asyncio.sleep(.6)
            await scene(20, "blue", remaining)
            if wrong_change:
                await until(ws, "task.updated", state="stopped")
                assert len(s.acted) == 1
                return
            second = (await until(ws, "computer.commands"))["cmds"][0]
            assert second["line"] == "press #1" and second["element"]["table"] == "t20"
            await ack(ws, second)
            await asyncio.sleep(.05)
            await scene(21, "red", ["Other", "Neutral"])
            await until(ws, "task.updated", state="done")
            assert len(s.acted) == 2
            assert model.calls[0]["images"] == 1

    asyncio.run(run())
