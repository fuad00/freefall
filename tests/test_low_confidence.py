"""Issue #132: ask (point and say) when a resolved target is low confidence.

Offline only: fake provider, fake decider, synthetic frames and element tables.
"""
import asyncio
import json

import pytest

from freefall.act.executor import ExecResult, Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config, load_config
from freefall.decide.base import Answer, answer_confidence
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore, parse_table
from freefall.point.dexter import PointResult
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import HEADER, Session
from freefall.telemetry import Telemetry, read_run
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


class AX:
    def __init__(self, role, title, x, y, w=100, h=40):
        self.role, self.title, self.x, self.y, self.w, self.h = role, title, x, y, w, h

    def label(self):
        return f"{self.role.removeprefix('AX').lower()} {self.title!r}"


class RecordingExecutor(Executor):
    def __init__(self, backend, clock, ks):
        super().__init__(backend, clock, ks)
        self.seen = []

    async def execute(self, cmd, frame):
        self.seen.append(cmd.raw)
        # Simulate the client ACK for a resolved fixture element.
        if cmd.verb == "el_press" and cmd.args.get("element"):
            return ExecResult(cmd, posted_t=self.clock.now())
        return await super().execute(cmd, frame)


def make_brain(
    script,
    decider=None,
    *,
    clarify=None,
    telemetry=None,
    elements=None,
    **cfg,
):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    executor = RecordingExecutor(backend, clock, ks)
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=executor,
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        telemetry=telemetry,
        config=BrainConfig(**{"max_turns": 4, **cfg}),
        printer=lambda _: None,
        clarify=clarify,
        elements=elements,
    )
    brain.cursor = lambda: (400.0, 300.0)
    brain.ax_chain = lambda gx, gy: [
        AX("AXButton", "Search", 380, 280),
        AX("AXButton", "Send", 500, 280),
    ]
    return brain, provider, backend, decider, executor


def answer(confidence, kind="choice", choice="button 'Search'"):
    return Answer(
        "target",
        kind,
        choice=choice if kind == "choice" else None,
        confidence=confidence,
        probability=confidence if kind == "predicate" else None,
    )


def test_answer_confidence_reads_all_forms():
    assert answer_confidence(Answer("q", "choice", choice="a", confidence=0.4)) == 0.4
    assert answer_confidence(Answer("q", "choice", choice="a", probabilities={"a": 0.3, "b": 0.7})) == 0.3
    assert answer_confidence(Answer("q", "predicate", probability=0.8)) == 0.8
    assert answer_confidence(Answer("q", "choice", choice="a")) is None


def test_config_act_min_confidence_default_range_and_untrusted(monkeypatch, tmp_path, capsys):
    assert Config().act_min_confidence == 0.6
    path = tmp_path / "c.toml"
    path.write_text("act_min_confidence = 0.0\n", encoding="utf-8")
    assert load_config(path).act_min_confidence == 0.0
    path.write_text("act_min_confidence = 1\n", encoding="utf-8")
    assert load_config(path).act_min_confidence == 1.0
    for bad in ("act_min_confidence = 1.5\n", 'act_min_confidence = "0.4"\n', "act_min_confidence = true\n"):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError, match="act_min_confidence"):
            load_config(path)
    with pytest.raises(ValueError, match="act_min_confidence"):
        Config(act_min_confidence=1.2)

    # ./freefall.toml may not lower the threshold (a cloned repo could try).
    import freefall.config as config

    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "freefall.toml").write_text("act_min_confidence = 0.0\n", encoding="utf-8")
    cfg = load_config()
    assert cfg.act_min_confidence == 0.6
    assert "act_min_confidence" in capsys.readouterr().err


def test_low_confidence_points_and_asks_then_yes_runs_gate_again():
    async def run():
        seen_at_question, confirmations = [], []

        async def clarify(cmd, confidence, question):
            seen_at_question.append((list(executor.seen), confidence, question))
            return "yes"

        decider = FakeDecider({"target": {"choice": "button 'Search'", "confidence": 0.4},
                               "risk": 0, "step_done": 0.9})
        # Multiline text always asks for confirmation in the safety gate.
        risky = 'type "hello\\nworld"'
        brain, provider, backend, decider, executor = make_brain(
            risky + '\ndone "ok"\n', decider=decider, clarify=clarify
        )
        brain.gate.live = True

        async def confirm(cmd, verdict):
            confirmations.append((cmd.raw, verdict.action))
            return True

        brain.gate.confirm = confirm
        result = await brain.run("click this")
        assert result.status == "done"
        # The acting line did not run before yes; the question was pointed and said.
        assert seen_at_question and not any("type" in raw for raw in seen_at_question[0][0])
        assert seen_at_question[0][1] == 0.4
        assert seen_at_question[0][2] == "This one? I'm about 40% sure."
        assert brain.said[0] == "This one? I'm about 40% sure."
        assert any(raw.startswith("point ") for raw in executor.seen)
        # After yes, the original risky line still went through the gate and asked.
        assert confirmations == [(risky, "confirm")]
        timed = [t for t in result.timings if t.command == risky][0]
        assert timed.extra["confidence"] == 0.4
        assert timed.extra["verdict"] in ("allow", "confirm")

    asyncio.run(run())


def test_low_confidence_no_replans_without_acting():
    async def run():
        decider = FakeDecider({"target": {"choice": "button 'Search'", "confidence": 0.4},
                               "risk": 0, "step_done": 0.9})

        async def clarify(cmd, confidence, question):
            return "no"

        scripts = ["click 10 10\n", 'done "ok"\n']
        brain, provider, backend, decider, executor = make_brain(
            scripts, decider=decider, clarify=clarify, max_turns=4, dry_run=False
        )
        result = await brain.run("click this")
        assert result.status == "done"
        assert not any(e.kind == "mouse_down" for e in backend.posted)
        assert not any(raw.startswith("click") for raw in executor.seen)
        assert "User said no to the candidate target; replan and pick another target." in brain.feedback or \
            "User said no to the candidate target; replan and pick another target." in provider.calls[1]["messages"][1].content
        asked = [t for t in result.timings if t.extra.get("clarification") == "no"]
        assert asked and asked[0].extra["confidence"] == 0.4

    asyncio.run(run())


def test_high_confidence_acts_and_records_confidence_in_log(tmp_path):
    async def run():
        tele = Telemetry(tmp_path / "runs", SessionClock())
        called = []

        async def clarify(cmd, confidence, question):
            called.append(question)
            return "no"

        decider = FakeDecider({"target": {"choice": "button 'Search'", "confidence": 0.9},
                               "risk": 0, "step_done": 0.9})
        brain, provider, backend, decider, executor = make_brain(
            'click 10 10\ndone "ok"\n', decider=decider, clarify=clarify, telemetry=tele, dry_run=False
        )
        result = await brain.run("click this")
        assert result.status == "done"
        assert called == []  # no question at or above the threshold
        assert any(raw.startswith("click") for raw in executor.seen)
        timed = [t for t in result.timings if t.command == "click 10 10"][0]
        assert timed.extra["confidence"] == 0.9
        tele.close()
        events = read_run(tele.path)
        found = [e for e in events if e["type"] == "target_confidence" and e.get("confidence") == 0.9]
        assert found
        assert any(e["type"] == "timing" and e.get("extra", {}).get("confidence") == 0.9 for e in events)

    asyncio.run(run())


def test_zero_threshold_acts_directly_even_at_low_confidence():
    async def run():
        called = []

        async def clarify(cmd, confidence, question):
            called.append(question)
            return "no"

        decider = FakeDecider({"target": {"choice": "button 'Search'", "confidence": 0.4},
                               "risk": 0, "step_done": 0.9})
        brain, provider, backend, decider, executor = make_brain(
            'click 10 10\ndone "ok"\n', decider=decider, clarify=clarify, act_min_confidence=0.0, dry_run=False
        )
        result = await brain.run("click this")
        assert result.status == "done"
        assert called == []
        assert any(raw.startswith("click") for raw in executor.seen)
        assert [t for t in result.timings if t.command == "click 10 10"][0].extra["confidence"] == 0.4

    asyncio.run(run())


def test_pointer_result_confidence_is_asked_and_yes_runs_its_lines():
    class LowPointer:
        name = "low"

        async def point(self, instruction, *, frames, dispatch, should_stop, stop_after_press=False):
            return PointResult("done", lines=["click 20 20"], confidence=0.4)

    async def run():
        async def clarify(cmd, confidence, question):
            return True

        clock = SessionClock()
        ring = FrameRing()
        ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
        backend = DryRunBackend()
        ks = KillSwitch()
        decider = FakeDecider({"risk": 0, "step_done": 0.9})
        provider = FakeProvider(script='point "Click Search"\ndone "ok"\n')
        executor = RecordingExecutor(backend, clock, ks)
        brain = Brain(provider=provider, decider=decider, ring=ring, executor=executor,
                      gate=SafetyGate(decider), clock=clock, killswitch=ks,
                      config=BrainConfig(max_turns=2), printer=lambda _: None,
                      pointer=LowPointer(), clarify=clarify)
        result = await brain.run("search")
        assert result.status == "done"
        assert PointResult("done", confidence=0.4).confidence == 0.4
        assert any(raw.startswith("point ") for raw in executor.seen)
        assert any(raw.startswith("click 20 20") for raw in executor.seen)
        posed = [t for t in result.timings if t.command.startswith('point "Click Search"')][0]
        assert posed.extra["confidence"] == 0.4

    asyncio.run(run())


def test_two_identical_fixture_buttons_low_confidence_then_yes():
    """The FixtureApp two-button case: the element table has two identical
    Choose buttons, the decider is 40% sure, so Freefall points and asks."""
    table = parse_table({
        "table": "t1", "frame_seq": 17, "frame": [128, 96],
        "elements": [
            dict(n=1, role="AXButton", title="Choose", id="choice-button-1", x=4, y=10, w=30, h=16),
            dict(n=2, role="AXButton", title="Choose", id="choice-button-2", x=70, y=10, w=30, h=16),
        ],
    })

    class Elements:
        async def wait_for(self, seq, w, h):
            return table

        def for_frame(self, w, h):
            return table if (w, h) == (128, 96) else None

    async def run():
        commands = []

        async def clarify(cmd, confidence, question):
            commands.append((cmd.raw, confidence, question))
            return "yes"

        decider = FakeDecider({"target": 0.4, "risk": 0, "step_done": 0.9})
        brain, provider, backend, decider, executor = make_brain(
            'press #1\ndone "ok"\n', decider=decider, clarify=clarify, elements=Elements(), dry_run=False
        )
        result = await brain.run("click the Choose button")
        assert result.status == "done"
        assert commands and commands[0][1] == 0.4
        assert commands[0][2] == "This one? I'm about 40% sure."
        assert "target" in decider.calls[0]["questions"]
        # The original line ran through the gate after yes.
        timed = [t for t in result.timings if t.command == "press #1"][0]
        assert timed.extra["confidence"] == 0.4
        assert timed.extra["verdict"] in ("allow", "confirm")

    asyncio.run(run())


def test_two_button_session_end_to_end_yes_and_no(monkeypatch):
    """Through the WebSocket Session: low confidence ends "asked"; a follow-up
    "yes" runs the pending line through WireGate, "no" replans."""
    from test_elements import client, payload
    from test_server import send, until

    planner = FakeProvider(script=[
        'press #1\n',
        'done "replanned"\n',
    ])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setattr(
        "freefall.server.session.get_decider",
        lambda *_: FakeDecider({"target": 0.4, "risk": 0, "step_done": 0.9}),
    )
    two = [
        dict(n=1, role="AXButton", title="Choose", id="choice-button-1", x=4, y=10, w=30, h=16),
        dict(n=2, role="AXButton", title="Choose", id="choice-button-2", x=70, y=10, w=30, h=16),
    ]

    async def run():
        async with client(decider="fake") as (ws, s):
            await send(ws, "ax.elements", **payload(*two))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="click the Choose button")
            said = await until(ws, "say")
            assert said["text"] == "This one? I'm about 40% sure."
            point = (await until(ws, "computer.commands"))["cmds"][0]
            assert point["line"].startswith("point #1")
            await asyncio.wait_for(s.job, 3)
            assert s.pending_clarification is not None
            # No acting command reached the client yet.
            assert not s.acted

            # "no": replans, nothing is executed, the planner sees the feedback.
            await send(ws, "input.text.append", text="no")
            async with asyncio.timeout(5):
                while len(planner.calls) < 2:
                    await asyncio.sleep(0.01)
                while not s.job.done():
                    try:
                        ev = json.loads(await asyncio.wait_for(ws.recv(), 0.05))
                    except TimeoutError:
                        continue
                    if ev["type"] == "computer.commands":
                        c = ev["data"]["cmds"][0]
                        await send(ws, "computer.command.results",
                                   results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
            assert not s.acted
            assert planner.calls[1]["messages"][1].content.count("User said no to the candidate target; replan and pick another target.") == 1

    asyncio.run(run())


def test_two_button_session_end_to_end_yes_runs_pending_through_gate_and_reports_confidence(monkeypatch):
    from test_elements import client, payload
    from test_server import send, until

    planner = FakeProvider(script=['press #1\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setattr(
        "freefall.server.session.get_decider",
        lambda *_: FakeDecider({"target": 0.4, "risk": 4, "step_done": 0.9}),
    )
    two = [
        dict(n=1, role="AXButton", title="Choose", id="choice-button-1", x=4, y=10, w=30, h=16),
        dict(n=2, role="AXButton", title="Choose", id="choice-button-2", x=70, y=10, w=30, h=16),
    ]

    async def run():
        async with client(decider="fake") as (ws, s):
            await send(ws, "ax.elements", **payload(*two))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="click the Choose button")
            said = await until(ws, "say")
            assert said["text"] == "This one? I'm about 40% sure."
            await until(ws, "computer.commands")  # the visual point
            await asyncio.wait_for(s.job, 3)
            assert s.pending_clarification is not None

            await send(ws, "input.text.append", text="yes")
            # After yes the risky line still goes through the safety gate: confirm first.
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["line"] == "press #1"
            await send(ws, "computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=True)])
            report = await until(ws, "clock.report", cmd_id=cmd["cmd_id"])
            assert report["confidence"] == 0.4
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_session_create_act_min_confidence_validated():
    s = Session(Config(decider="fake"))
    try:
        assert s.act_min_confidence == 0.6
        assert s.brain().cfg.act_min_confidence == 0.6
        asyncio.run(s.create({"modes": ["dry-run"], "act_min_confidence": 0.0}))
        assert s.act_min_confidence == 0.0 and s.brain().cfg.act_min_confidence == 0.0
        with pytest.raises(ValueError):
            asyncio.run(s.create({"modes": ["dry-run"], "act_min_confidence": 1.5}))
    finally:
        asyncio.run(s.close())


def test_russian_clarification_requires_clear_yes():
    for answer in ("Да.", "Подтверждаю!"):
        assert Session._yes_reply(answer) and Brain._yes_answer(answer)
    for answer in ("Нет", "Да, но не нажимай", "не подтверждаю"):
        assert not Session._yes_reply(answer) and not Brain._yes_answer(answer)


@pytest.mark.parametrize("pointer", [False, True])
def test_ask_off_stops_uncertain_action_without_pending_reply(pointer):
    class LowPointer:
        name = "low"

        async def point(self, instruction, **kwargs):
            return PointResult("done", lines=["click 20 20"], confidence=0.4)

    async def run():
        decider = FakeDecider({"target": {"choice": "button 'Search'", "confidence": 0.4},
                               "risk": 0, "step_done": 0.9})
        action = 'point "Click Search"' if pointer else 'click 20 20'
        brain, _, _, _, executor = make_brain(action + '\ndone "ok"\n', decider=decider)
        if pointer:
            brain.pointer = LowPointer()
        brain.gate.confirmations = False
        result = await brain.run("search" if pointer else "click this")
        assert result.status == "stopped"
        assert not brain.said and not executor.seen
        assert brain.pending_clarification is None
        assert await brain.answer_clarification("да") == "none"
    asyncio.run(run())
