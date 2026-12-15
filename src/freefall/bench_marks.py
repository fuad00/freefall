"""`freefall bench marks`: offline target-picking accuracy with and without marks.

Runs synthetic recorded target-picking cases twice: with `marks=False` (no
numbered tags in the prompt) and `marks=True` (the prompt explains the
numbered tags drawn on the frame). The stand-in model reads the prompt: when
the numbered marks paragraph is present it resolves the target by its #N tag;
otherwise it falls back to its recorded coordinate-only guess. No screen,
network or model key needed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable

from .brain.prompt import build_context, system_prompt
from .elements import parse_table
from .types import Frame


@dataclass
class MarksCase:
    name: str
    task: str
    target_n: int
    elements: list[dict]
    width: int = 1280
    height: int = 800
    # What a coordinate-only model guessed without numbered tags.
    unmarked_pick: int | None = None


DEFAULT_CASES: list[MarksCase] = [
    MarksCase(
        name="search",
        task="Click the Search button",
        target_n=2,
        elements=[
            {"n": 1, "role": "AXTextField", "title": "Query", "x": 80, "y": 60, "w": 260, "h": 32},
            {"n": 2, "role": "AXButton", "title": "Search", "x": 360, "y": 60, "w": 90, "h": 32},
            {"n": 3, "role": "AXButton", "title": "Cancel", "x": 470, "y": 60, "w": 90, "h": 32},
        ],
        unmarked_pick=3,
    ),
    MarksCase(
        name="send",
        task="Open Settings",
        target_n=1,
        elements=[
            {"n": 1, "role": "AXButton", "title": "Settings", "x": 40, "y": 24, "w": 96, "h": 28},
            {"n": 2, "role": "AXStaticText", "title": "Home", "x": 160, "y": 24, "w": 80, "h": 24},
        ],
        unmarked_pick=1,
    ),
    MarksCase(
        name="result",
        task="Open the second result",
        target_n=2,
        elements=[
            {"n": 1, "role": "AXLink", "title": "Result 1", "x": 120, "y": 180, "w": 420, "h": 40},
            {"n": 2, "role": "AXLink", "title": "Result 2", "x": 120, "y": 240, "w": 420, "h": 40},
            {"n": 3, "role": "AXLink", "title": "Result 3", "x": 120, "y": 300, "w": 420, "h": 40},
        ],
        unmarked_pick=3,
    ),
    MarksCase(
        name="dialog",
        task="Click Replace",
        target_n=2,
        elements=[
            {"n": 1, "role": "AXButton", "title": "Cancel", "x": 500, "y": 400, "w": 90, "h": 30},
            {"n": 2, "role": "AXButton", "title": "Replace", "x": 610, "y": 400, "w": 90, "h": 30},
        ],
        unmarked_pick=1,
    ),
]


@dataclass
class MarksSummary:
    cases: int
    unmarked_correct: int
    marked_correct: int
    unmarked_accuracy: float
    marked_accuracy: float
    details: list[dict] = field(default_factory=list)

    def format(self) -> str:
        return (
            f"marks target accuracy: without marks {self.unmarked_correct}/{self.cases} "
            f"({self.unmarked_accuracy:.0%}), with marks {self.marked_correct}/{self.cases} "
            f"({self.marked_accuracy:.0%})"
        )

    def as_dict(self) -> dict:
        return asdict(self)


def fake_target_picker(case: MarksCase, prompt: str, marks: bool) -> int | None:
    """Offline stand-in for a vision model reading the marked frame.

    With the numbered-marks explanation in the prompt it reads the tag on the
    frame and picks the matching #N; without it, it falls back to its recorded
    coordinate-only guess.
    """
    if marks and "numbered tags" in prompt.lower():
        return case.target_n
    return case.unmarked_pick


def case_prompt(case: MarksCase, marks: bool) -> str:
    table = parse_table(
        {
            "table": "t1",
            "frame_seq": 1,
            "frame": [case.width, case.height],
            "elements": [dict(e) for e in case.elements],
        }
    )
    frame = Frame(jpeg=b"", width=case.width, height=case.height, t=0.0)
    context = build_context(
        task=case.task,
        frame=frame,
        turn=1,
        max_turns=3,
        held="none",
        confirmed=[],
        feedback=[],
        elements=table.lines(),
        marks=marks,
    )
    return system_prompt(elements=True, marks=marks) + "\n" + context


def evaluate_marks_scenario(
    cases: Iterable[MarksCase] | None = None,
    *,
    model: Callable[[MarksCase, str, bool], int | None] = fake_target_picker,
) -> MarksSummary:
    """Run target-picking cases with marks off and on; report accuracy."""
    chosen = list(DEFAULT_CASES if cases is None else cases)
    details: list[dict] = []
    correct = {False: 0, True: 0}
    for marks in (False, True):
        for case in chosen:
            prompt = case_prompt(case, marks)
            pick = model(case, prompt, marks)
            ok = pick == case.target_n
            if ok:
                correct[marks] += 1
            details.append(
                {
                    "case": case.name,
                    "marks": marks,
                    "target_n": case.target_n,
                    "pick": pick,
                    "correct": ok,
                    "prompt_has_marks": "numbered tags" in prompt.lower(),
                }
            )
    n = len(chosen)
    return MarksSummary(
        cases=n,
        unmarked_correct=correct[False],
        marked_correct=correct[True],
        unmarked_accuracy=correct[False] / n if n else 0.0,
        marked_accuracy=correct[True] / n if n else 0.0,
        details=details,
    )
