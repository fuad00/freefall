"""Set-of-Mark numbered frame annotations: config, prompt, session and bench.

Offline only: synthetic frames, FakeProvider/FakeDecider, no OS input.
"""

import asyncio
import json

import pytest

from freefall.bench_marks import evaluate_marks_scenario
from freefall.brain.prompt import build_context, system_prompt
from freefall.cli import _config_from_args, build_parser, main
from freefall.config import Config, load_config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import Session
from freefall.types import Frame

from test_elements import FIELD, RESULT, SEARCH, SEND, payload
from test_server import frame, send, until
from ws_test_server import socket_dir, ws_connection


# ------------------------------------------------------------------ config
def test_marks_config_default_toml_env_and_validation(tmp_path, monkeypatch):
    assert Config().marks is False
    path = tmp_path / "freefall.toml"
    path.write_text("marks = true\n", encoding="utf-8")
    assert load_config(path).marks is True
    path.write_text('marks = "yes"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="marks"):
        load_config(path)
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("FREEFALL_MARKS", "1")
    assert load_config(path).marks is True
    monkeypatch.setenv("FREEFALL_MARKS", "0")
    assert load_config(path).marks is False


def test_marks_cli_flag_on_run_and_serve(tmp_path):
    parser = build_parser()
    assert parser.parse_args(["run", "--text", "x"]).marks is None
    assert parser.parse_args(["run", "--text", "x", "--marks"]).marks is True
    assert parser.parse_args(["serve"]).marks is None
    assert parser.parse_args(["serve", "--marks"]).marks is True
    path = tmp_path / "freefall.toml"
    path.write_text("marks = true\n", encoding="utf-8")
    cfg = _config_from_args(parser.parse_args(["run", "--config", str(path), "--text", "x"]))
    assert cfg.marks is True
    cfg = _config_from_args(parser.parse_args(["serve", "--config", str(path)]))
    assert cfg.marks is True


# ------------------------------------------------------------------ prompt
def test_prompt_mentions_numbered_tags_only_when_marks_are_on():
    off = system_prompt(elements=True)
    on = system_prompt(elements=True, marks=True)
    assert "numbered tags" not in off.lower()
    assert "numbered tags" in on.lower()
    assert "numbered tags" not in system_prompt(guide=True, elements=True).lower()
    assert "numbered tags" in system_prompt(guide=True, elements=True, marks=True).lower()

    f = Frame(jpeg=b"", width=128, height=96, t=0.0)
    common = dict(task="x", frame=f, turn=1, max_turns=2, held="none", confirmed=[], feedback=[],
                  elements=['#1 button "Search" @20,20'])
    ctx_off = build_context(**common)
    ctx_on = build_context(**common, marks=True)
    assert "numbered tags" not in ctx_off.lower()
    assert "numbered tags" in ctx_on.lower()


# ------------------------------------------------------------------ protocol/session
async def until_event(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            assert event["session"] and event["id"] and event["ts"] >= 0
            if event["type"] == kind and fields.items() <= event["data"].items():
                return event


def test_frame_meta_marks_is_validated_and_gated_by_config():
    async def run(marks):
        s = Session(Config(provider="fake", decider="fake", marks=marks))
        try:
            s.media(frame())
            with pytest.raises(ValueError):
                await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 17, "marks": "yes"}}))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 17, "marks": True}}))
            return s.ring.newest().meta.get("marks")
        finally:
            s.tasks.close()

    assert asyncio.run(run(False)) is None
    assert asyncio.run(run(True)) is True


async def run_marks_session(marks: bool, planner: FakeProvider) -> dict:
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search", marks=marks))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode="dry-run", modes=["dry-run", "background", "drive"],
                       target_app="FixtureApp")
            created = await until_event(ws, "session.created", brain="freefall/0.2")
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            meta = dict(seq=17, display=7)
            if marks:
                meta["marks"] = True
            await send(ws, "media.frame.meta", **meta)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            await send(ws, "ax.elements", **payload(FIELD, SEARCH, SEND, RESULT))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press search")
            cmds = []
            for _ in range(2):
                c = (await until(ws, "computer.commands"))["cmds"][0]
                cmds.append(c)
                await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
            await until(ws, "task.updated", state="done")
            assert cmds[0]["line"] == "press #2" and cmds[0]["element"] == {"table": "t1", "n": 2}
            assert cmds[1]["line"].startswith("done")
            assert planner.calls
            return {
                "created": created["data"],
                "system": planner.calls[0]["messages"][0].content,
                "context": planner.calls[0]["messages"][1].content,
                "element": cmds[0]["element"],
            }


def test_marks_on_and_off_resolve_press_n_to_the_same_element(monkeypatch):
    results = {}
    for marks in (False, True):
        planner = FakeProvider(script=['press #2\ndone "ok"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_, p=planner: p)
        results[marks] = asyncio.run(run_marks_session(marks, planner))

    assert results[False]["element"] == results[True]["element"] == {"table": "t1", "n": 2}
    assert "marks" not in results[False]["created"]
    assert results[True]["created"]["marks"] is True
    assert "numbered tags" not in results[False]["system"].lower()
    assert "numbered tags" in results[True]["system"].lower()
    assert '#2 button "Search"' in results[False]["context"]
    assert '#2 button "Search"' in results[True]["context"]
    assert "numbered tags" not in results[False]["context"].lower()
    assert "numbered tags" in results[True]["context"].lower()


# ------------------------------------------------------------------ bench
def test_bench_marks_scenario_reports_accuracy_with_and_without_marks():
    summary = evaluate_marks_scenario()
    assert summary.cases == 4
    assert summary.unmarked_correct == 1 and summary.marked_correct == 4
    assert summary.unmarked_accuracy < summary.marked_accuracy == 1.0
    text = summary.format()
    assert "without marks 1/4 (25%)" in text
    assert "with marks 4/4 (100%)" in text
    for row in summary.details:
        assert row["prompt_has_marks"] is row["marks"]


def test_cli_bench_marks_runs_offline(capsys):
    assert main(["bench", "marks"]) == 0
    out = capsys.readouterr().out
    assert "without marks" in out and "with marks" in out and "100%" in out
