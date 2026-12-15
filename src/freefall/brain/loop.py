"""The planner loop.

Per turn: take the newest frame, build context, stream the model, parse each
complete line and push it onto a dispatch queue while the model keeps
writing. A single dispatcher task runs safety -> executor in order. After the
stream ends, wait for the screen to react, then start the next turn with the
newest frame, held modifiers and confirmed commands.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol, Sequence, TextIO

from ..act.events import HeldState, OSEvent
from ..act.executor import ExecResult
from ..act.mapping import Mapping
from ..clock import ActionTiming, SessionClock
from .. import draw
from ..commands import (
    ELEMENT_REF_VERBS,
    GUIDE_VERBS,
    MAX_LABEL_CHARS,
    MUTATING,
    NORM1000,
    Command,
    LineParser,
    Rejected,
    coordinate_space,
    element_name,
    element_describe,
    parse_line,
    quote,
)
from ..decide import base as dq
from ..decide.base import Decider
from ..elements import MAX_ELEMENTS
from ..providers.base import Message, Provider
from ..safety.gate import FOCUS_KEYS, MODIFIER_KEYS, SafetyGate, Verdict, leaves_field_at
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..types import Frame
from ..platforms import resolve_platform
from .prompt import build_context, system_prompt

DEICTIC = re.compile(r"\b(this|that|these|those|here|there|it)\b", re.I)
# How long a run or batch that ends on an error, a cancel or a closed
# connection waits for the move back and release that let go of the mouse.
LET_GO_TIMEOUT_S = 3.0

# Roles that keep keyboard focus once clicked or pressed (Return there
# submits the field's form or does nothing; it presses no button).
# "field" and "combobox": the roles the Rust clients (Windows, Linux) report.
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "field", "combobox"}


def moves_focus(cmd: Command) -> bool:
    """A line after which keyboard focus may be somewhere else: the client's
    last focus report no longer counts until a newer one arrives."""
    v, a = cmd.verb, cmd.args
    if v in ("el_focus", "el_type", "el_press", "click", "double", "drag", "open", "type"):
        return True
    if v in ("hold", "release"):
        # Any key but a lone modifier: arrows, Escape, letters with a held
        # Cmd (a shortcut may open a window) all may move focus.
        return a.get("key") == "all" or a.get("key") not in MODIFIER_KEYS
    # Every press but plain modifiers: arrows move through a list or a
    # dialog's buttons, Escape closes a sheet, Cmd+N opens a window.
    return v == "press" and not set(a["keys"]) <= MODIFIER_KEYS


@dataclass
class BrainConfig:
    max_turns: int = 30
    max_seconds: float = 180.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    dry_run: bool = True
    verify_done: bool = True
    done_threshold: float = 0.5  # step_done below this: keep going, or report unverified
    # After a turn that acted but did not say done, ask step_done about the
    # whole task while the next planner turn starts; at or above this the task
    # ends verified and that turn's commands never run. None disables it.
    early_done_threshold: float | None = 0.8
    replan_check: bool | None = None  # default: on in live mode only
    replan_min_area: float = 0.02  # changes smaller than this share of the frame never trigger needs_replan
    show_events: bool = True
    # How the planner writes X Y: "auto" (the provider's convention), "pixels"
    # or "norm1000" (a 0-1000 grid, converted to the frame's pixels).
    coordinate_space: str = "auto"
    # The user's spoken language (ISO 639-1, "" = not set): a hint in the
    # planner prompt. Command words stay English whatever it is.
    language: str = ""
    # Maximum accessibility element rows in each planner prompt; rows over
    # budget are ranked by relevance and the rest are hidden.
    element_budget: int = MAX_ELEMENTS
    # Guide mode: the teaching prompt, and every line outside GUIDE_VERBS is
    # refused here before the safety gate or the client sees it. A turn that
    # does not ask to inspect ends the run: the user acts next.
    guide: bool = False
    # The client's OS from session.create: macos, windows or linux. The
    # planner prompt names ctrl shortcuts instead of cmd off macOS.
    platform: str | None = None  # None: the brain's own OS (platforms.py)
    # The client draws every shape, the answer card and ink (capability
    # `draw`). Off: only point and the four v1 ink lines go out; other draw
    # lines are refused here with feedback.
    draw: bool = True
    # The model sees its own drawings in the screenshots (the client lets
    # the drawing layer into capture). The prompt says which marks are its own.
    draw_visible: bool = False
    # The Freefall app client runs the lines: it can `open "Name"` (prompt.py).
    app_client: bool = False
    # Background mode: input goes to one app's pid, so global shortcuts
    # (Spotlight, Start, the app switcher) never reach the system. They are
    # refused here with feedback, and the rest of that turn is skipped: its
    # typing would land in the target app instead.
    background: bool = False
    act_min_confidence: float = 0.6
    russian_replies: bool = False
    review_actions: bool = False
    max_replans: int = 6
    max_idle_turns: int = 3

    def __post_init__(self):
        if type(self.element_budget) is not int or self.element_budget < 1:
            raise ValueError("element_budget must be a positive integer")


# Shortcuts the system handles, not the app in front, per platform. Key names
# are the parsed ones: win and super are `cmd`, alt is `option`, ctrl is
# `control`. control+space is left out on purpose: in an editor it is the
# app's own completion shortcut.
GLOBAL_COMBOS = {
    "macos": [{"cmd", "space"}, {"cmd", "option", "space"}, {"cmd", "tab"}, {"cmd", "shift", "tab"}],
    "windows": [
        {"cmd"},
        {"cmd", "s"},
        {"cmd", "r"},
        {"cmd", "tab"},
        {"control", "escape"},
        {"option", "tab"},
        {"option", "shift", "tab"},
    ],
    "linux": [
        {"cmd"},
        {"cmd", "space"},
        {"cmd", "tab"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        {"option", "f2"},
    ],
}

# Commands whose target is a screen element or point (a resolved candidate).
TARGET_ACTING_VERBS = {
    "move", "click", "double", "drag", "scroll", "type", "press", "focus",
    "el_press", "el_type", "el_focus",
}
NO_WORDS = {"no", "n", "nope", "nah", "cancel", "stop", "wrong"}
YES_WORDS = {"да", "подтверждаю", "верно", "давай", "yes", "y", "yeah", "yep", "ok", "okay", "sure", "correct", "confirm", "do it"}



def global_shortcut(cmd: Command, platform: str | None = None) -> bool:
    """True for a `press` of a system-wide shortcut on this platform, such as
    cmd+space on macOS or win or alt+tab on Windows."""
    if cmd.verb != "press":
        return False
    keys = {k.removeprefix("right") if k.startswith("right") and k != "right" else k for k in cmd.args["keys"]}
    return keys in GLOBAL_COMBOS[resolve_platform(platform)]


def same_app(opened: str, front: str) -> bool:
    """Is `front` (the frontmost app's name) what `open "opened"` asked for?
    Loose: "Chrome" matches "Google Chrome"; a folder opens in Finder."""
    a = opened.strip().lower().removesuffix(".app").strip()
    b = front.strip().lower().removesuffix(".app").strip()
    return bool(a and b) and (a in b or b in a or b == "finder")


@dataclass
class PendingClarification:
    """A low-confidence target resolution waiting for the user's yes/no."""

    command: Command | None
    timing: ActionTiming
    frame: Frame | None
    confidence: float
    question: str
    candidate: Command | None = None
    lines: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    status: str  # done | asked | unverified | max_turns | timeout | stopped | stuck | error
    summary: str = ""
    turns: int = 0
    commands: int = 0
    timings: list[ActionTiming] = field(default_factory=list)
    error: str | None = None
    verified_p: float | None = None  # step_done probability when the model said done


class Printer:
    def __init__(self, clock: SessionClock, out: TextIO | None = None):
        self.clock = clock
        self.out = out or sys.stdout

    def __call__(self, msg: str) -> None:
        self.out.write(f"[{self.clock.now():7.3f}] {msg}\n")
        self.out.flush()

    def raw(self, msg: str) -> None:
        self.out.write(msg + "\n")
        self.out.flush()


def _mono_to_session(clock: SessionClock, mono: float | None) -> float | None:
    return None if mono is None else clock.from_mono(mono)


class FrameSource(Protocol):
    def latest(self, n: int = 1) -> list[Frame]: ...
    def newest(self) -> Frame | None: ...
    async def wait_first(self, timeout: float = 5) -> Frame | None: ...
    async def wait_change_after(self, t: float, timeout: float) -> Frame | None: ...


class CommandSink(Protocol):
    held: HeldState
    killswitch: KillSwitch

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult: ...
    def release_all(self) -> list[OSEvent]: ...


class Brain:
    # A mutating line, or a line a `point` returns, that is denied, declined
    # or fails stops the run (public #296): the lines after it were planned
    # on it having run, and a failed `open` would leave queued typing aimed
    # at the previous app. The server's brain stops or recovers on each line
    # in its own _dispatch.
    stops_on_refused_line = True

    def __init__(
        self,
        *,
        provider: Provider,
        decider: Decider | None,
        ring: FrameSource,
        executor: CommandSink,
        gate: SafetyGate,
        clock: SessionClock,
        telemetry: Telemetry | None = None,
        tasks: TaskStore | None = None,
        killswitch: KillSwitch | None = None,
        config: BrainConfig | None = None,
        printer: Printer | Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[float, float]] | None = None,
        ax_chain: Callable[[float, float], list] | None = None,
        user_idle: Callable[[], float] | None = None,
        pointer=None,
        elements=None,
        app_notes=None,
        clarify: Callable[[Command, float, str], Awaitable[str | bool] | str | bool] | None = None,
    ):
        self.provider = provider
        # The user's per-app notes (app_notes.AppNotes); None = none sent.
        self.app_notes = app_notes
        # Pointer lane for `point "..."` lines; None = not available here.
        self.pointer = pointer
        # Accessibility element tables from the client (elements.ElementStore);
        # None = no tables here, coordinates only.
        self.elements = elements
        self.table = None  # the table shown to the model this turn
        # Where the pointer and keyboard focus will be once the lines assessed
        # so far have run (safety gate targets, `_plan`), and where the
        # held mouse button went down.
        self._pointer_at: tuple[int, int] | None = None
        self._focus: dict | None = None  # planned keyboard focus, None = unknown
        self._client_stale = False  # a line planned this turn moves focus: the client's report is old
        self._planned_held: set[str] = set()  # keys held once the planned lines have run
        self._hold_points: dict[int, tuple[int, int] | None] = {}  # id(hold mouse line) -> where it presses
        self._held_at: tuple[int, int] | None = None  # where the held mouse button went down
        self._focus_moved_t = 0.0  # monotonic time the last focus-moving line ran
        self._releasing = False  # letting go of a held mouse button as a run ends: the stop checks let it through
        self._moving_back = False  # the let-go move back is out and has not finished
        self.decider = decider
        self.ring = ring
        self.space = coordinate_space(provider, (config or BrainConfig()).coordinate_space)
        self.executor = executor
        self.gate = gate
        self.clock = clock
        self.telemetry = telemetry
        self.tasks = tasks or TaskStore()
        self.killswitch = killswitch or executor.killswitch
        self.cfg = config or BrainConfig()
        self.print = printer or Printer(clock)
        self.cursor = cursor
        self.ax_chain = ax_chain
        self.user_idle = user_idle
        self.confirmed: list[str] = []
        self.feedback: list[str] = []
        self.transcript: list[str] = []
        self.hints: list[str] = []
        # Hints that go to the model but stay out of run logs (the user's memory).
        self.private_hints: list[str] = []
        self.timings: list[ActionTiming] = []
        self.extra_images: list[Frame] = []
        self.interrupted = asyncio.Event()
        self.task_from_partial = False
        self._done_summary: str | None = None
        self._last_dispatch_t: float | None = None
        self._watchers: list[asyncio.Task] = []  # app-response clocks, outlive their turn
        self._hold: asyncio.Event | None = None  # set = the next turn's commands may run
        self._turn_mutated = False
        self.last_point = None  # PointResult of the last `point` line
        self._inspected = False  # guide: this turn asked to inspect, so another turn follows
        self._showed = False  # guide: this turn had a line that was not refused
        self._refused_turn = False  # background: a global shortcut was refused, skip the rest of the turn
        self._turn_rejected = False  # a line could not be parsed or validated
        self._opened: str | None = None  # name of the last `open "..."` that ran
        self.said: list[str] = []  # say lines, in order (guide answers, follow-up context)
        # Resolved target from the decider (ground_target / ambiguous element)
        # or the pointer lane, with the confidence it reported.
        self.target_confidence: float | None = None
        self.target_candidate: Command | None = None
        self.target_label: str = ""
        self.target_source: str = ""
        # Injectable answer hook; None in a Session, which resumes on the next
        # "yes"/"no" utterance instead.
        self.clarify = clarify
        self.pending_clarification: PendingClarification | None = None
        self._clarification_asked = False  # waiting for a Session reply: skip the rest of the turn
        self._clarification_no = False  # user said no: replan on the next turn
        self._in_pointer = False
        self.recent_elements: list[int] = []  # element ids used recently, oldest first
        # Verbs this turn ran (refused and denied lines included): a turn of
        # only say (and note/task) lines is a question to the user.
        self._turn_verbs: set[str] = set()
        self.draw_budget = draw.DrawBudget()
        # Repeated-step guard: the action lines of this turn and of the last
        # turn that acted, and how many turns in a row repeated them.
        self._turn_actions: list[str] = []
        self._prev_actions: list[str] = []
        self._repeat_streak = 0
        self._repeat_blocked: list[str] = []  # display lines for the stuck result

    # ------------------------------------------------------------------ utils
    def _log(self, type_: str, **fields) -> None:
        if self.telemetry:
            self.telemetry.event(type_, **fields)

    def focused_element(self) -> dict | None:
        """The client's reported AX focus ({role, title}), or None."""
        return None

    def _remember_element(self, n) -> None:
        if type(n) is not int:
            return
        if n in self.recent_elements:
            self.recent_elements.remove(n)
        self.recent_elements.append(n)
        del self.recent_elements[:-16]

    def interrupt(self, reason: str = "user input") -> None:
        """Called from the input monitor (any thread) when the user takes over."""
        self.interrupted.set()
        self._log("interrupt", reason=reason)

    def add_utterance(self, text: str) -> None:
        """Final transcript. If the task started from a partial, upgrade it."""
        self.transcript.append(text)
        if self.task_from_partial and getattr(self, "task", None):
            self.task_from_partial = False
            if text.strip() != self.task.strip():
                self.feedback.append(f"The user finished speaking; full request: {text!r}")
                self.task = text

    def _cursor_px(self, frame: Frame) -> tuple[int, int] | None:
        if not self.cursor or frame.display is None:
            return None
        try:
            gx, gy = self.cursor()
        except Exception:
            return None
        return Mapping.for_frame(frame).to_shot(gx, gy)

    async def _decide(self, questions, *, text: str, images=()) -> list | None:
        if self.decider is None:
            return None
        t0 = time.perf_counter()
        try:
            answers = await asyncio.wait_for(self.decider.decide(questions, text=text, images=list(images)), 8.0)
        except Exception as exc:
            self.print(f"decide {','.join(q.name for q in questions)} failed: {type(exc).__name__}: {str(exc)[:120]}")
            self._log("decision_error", questions=[q.name for q in questions], error=str(exc)[:300])
            return None
        ms = (time.perf_counter() - t0) * 1000
        self._log(
            "decision",
            backend=getattr(self.decider, "name", ""),
            ms=round(ms, 1),
            answers=[{k: v for k, v in a.__dict__.items() if v is not None} for a in answers],
        )
        return answers

    # --------------------------------------------------------------- grounding
    def _record_target(
        self,
        confidence: float | None,
        candidate: Command | None,
        label: str = "",
        *,
        source: str = "decider",
    ) -> None:
        """Remember a resolved target and its confidence for the next action."""
        if confidence is not None:
            confidence = max(0.0, min(1.0, float(confidence)))
        self.target_confidence = confidence
        self.target_candidate = candidate
        self.target_label = label
        self.target_source = source

    async def resolve_target(
        self,
        options: list[str],
        *,
        text: str = "",
        images: Sequence[Frame] = (),
        candidate: Command | None = None,
    ) -> str | None:
        """Ask the decider which candidate the user means; remember confidence."""
        if not options:
            return None
        answers = await self._decide([dq.target(options)], text=text, images=list(images))
        if not answers or answers[0].choice is None:
            return None
        choice = answers[0].choice
        confidence = dq.answer_confidence(answers[0])
        self._record_target(confidence, candidate, choice, source="decider")
        return choice

    async def ground_target(self, utterance: str, frame: Frame) -> None:
        """Resolve 'this/that' to an AX element near the cursor via `target`."""
        if not DEICTIC.search(utterance) or not self.ax_chain or not self.cursor or frame.display is None:
            return
        try:
            gx, gy = self.cursor()
            chain = self.ax_chain(gx, gy)
        except Exception:
            return
        labels, seen = [], set()
        for el in chain:
            lbl = el.label()
            if lbl not in seen:
                seen.add(lbl)
                labels.append((lbl, el))
        if len(labels) < 2:
            if labels:
                self.hints.append(f"Element under the cursor: {labels[0][0]}")
            return
        answers = await self._decide(
            [dq.target([l for l, _ in labels])], text=f"User said: {utterance}", images=[frame]
        )
        if not answers or answers[0].choice is None:
            return
        choice = answers[0].choice
        el = dict(labels)[choice]
        m = Mapping.for_frame(frame)
        center_px = m.to_shot(el.x + el.w / 2, el.y + el.h / 2) if el.w else None
        center = center_px
        if center and self.space == NORM1000:
            center = (round(center[0] * 1000 / frame.width), round(center[1] * 1000 / frame.height))
        where = f" at {center[0]} {center[1]}" if center else ""
        candidate = None
        if center_px:
            candidate = Command(
                "point_at",
                {"x": center_px[0], "y": center_px[1], "label": choice},
                f"point {center_px[0]} {center_px[1]} {quote(choice)}",
            )
        confidence = dq.answer_confidence(answers[0])
        self._record_target(confidence, candidate, choice, source="decider")
        self.hints.append(f"User most likely means: {choice}{where}")
        self.print(f"target -> {choice}{where}")

    async def _resolve_ambiguous_target(self, cmd: Command, frame: Frame) -> None:
        """When a command targets an element that shares its role and name with
        another element in the table, ask the decider which candidate the user
        meant and remember the reported confidence."""
        if self.decider is None or self.table is None or self._in_pointer:
            return
        table = self.table
        target_el = None
        table_id = None
        if cmd.verb in {"el_press", "el_type", "el_focus", "el_point"}:
            target_el = cmd.args.get("element")
            table_id = cmd.args.get("table") or getattr(table, "table", None)
        elif cmd.verb in {"click", "double", "drag", "scroll", "move"}:
            x = cmd.args.get("x", cmd.args.get("x1"))
            y = cmd.args.get("y", cmd.args.get("y1"))
            if x is None or y is None:
                return
            hits = [(el["w"] * el["h"], n, el) for n, el in table.elements.items()
                    if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]]
            if not hits:
                return
            _, _, target_el = min(hits, key=lambda h: (h[0], h[1]))
        if not isinstance(target_el, dict):
            return
        name, role = element_name(target_el), str(target_el.get("role") or "")
        if not name:
            return
        matches = [
            (n, el) for n, el in table.elements.items()
            if str(el.get("role") or "") == role and element_name(el) == name
        ]
        if len(matches) < 2:
            return
        if table_id is not None and table_id != getattr(table, "table", None):
            return
        options = [
            f"#{n} {role.removeprefix('AX').lower()} {quote(name)} @{el['x'] + el['w'] // 2},{el['y'] + el['h'] // 2}"
            for n, el in matches
        ]
        answers = await self._decide(
            [dq.target(options)],
            text=f"Task: {getattr(self, 'task', '')}\nUser said: {' | '.join(self.transcript[-2:])}\n"
                 f"The action targets this element; which candidate did the user mean?",
            images=[frame],
        )
        if not answers or answers[0].choice is None:
            return
        choice = answers[0].choice
        picked = next(((n, el) for (n, el), opt in zip(matches, options) if opt == choice), None)
        low = choice.strip().lower()
        if picked is None:
            picked = next(((n, el) for n, el in matches if str(n) == low.lstrip("#")), None)
        if picked is None:
            picked = next(((n, el) for n, el in matches if element_name(el).lower() == low), None)
        if picked is None:
            picked = next(((n, el) for i, (n, el) in enumerate(matches) if low and low in options[i].lower()), matches[0])
        n, el = picked
        label = element_name(el)[:MAX_LABEL_CHARS]
        candidate = Command(
            "el_point",
            {"el": n, "element": el, "table": getattr(table, "table", None), "label": label},
            f"point #{n}" + (f" {quote(label)}" if label else ""),
            cmd.index,
        )
        confidence = dq.answer_confidence(answers[0])
        self._record_target(confidence, candidate, label or f"#{n}", source="decider")

    # ---------------------------------------------------------------- dispatch
    def refuses(self, cmd: Command) -> bool:
        """Guide mode never acts: True for every line it does not allow.
        A failed point or a Background shortcut skips the rest of the turn,
        but never the move back and release that let go of the mouse."""
        if not self._releasing and (
            self._refused_turn or (self.cfg.background and global_shortcut(cmd, self.cfg.platform))
        ):
            return True
        return self.cfg.guide and cmd.verb not in GUIDE_VERBS

    def _not_run(self, cmd: Command) -> None:
        """A line that did not run (refused, skipped, denied or failed) was
        planned at stream time as if it would: drop the focus it planned."""
        if moves_focus(cmd):
            self._focus = None

    def _refuse(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> None:
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        if not self.cfg.guide:
            # Never accept a `done` from a turn whose plan could not run.
            if self._refused_turn:
                self.confirmed.append(f"{cmd.as_written} (skipped: an earlier line was refused)")
            else:
                self._refused_turn = True
                self.confirmed.append(f"{cmd.as_written} (refused: background mode)")
                can_open = self.cfg.app_client and resolve_platform(self.cfg.platform) == "macos"
                how = (
                    'To launch or switch to an app write open "App Name".'
                    if can_open
                    else "Work inside the app you are given, or click inside one of its windows."
                )
                self.feedback.append(
                    f"{cmd.as_written} refused: in Background mode keys reach only the app in front, so system "
                    f"shortcuts (app search, the app switcher) do nothing. {how} The rest of that turn was skipped."
                )
                self.print(f"  REFUSED {cmd.raw}: background mode")
                self._log("background_refused", line=cmd.raw)
            self._finish_timing(timing)
            return
        self.confirmed.append(f"{cmd.as_written} (refused: guide mode never acts)")
        self.feedback.append(
            f"{cmd.as_written} refused: Guide mode never acts. Show it with point, circle or arrow "
            "and let the user do it."
        )
        self.print(f"  REFUSED {cmd.raw}: guide mode")
        self._log("guide_refused", line=cmd.raw)
        self._finish_timing(timing)

    def refuses_draw(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Check a draw line once (capability and limits). True: refused here,
        with feedback for the model; the run goes on (a drawing is not an action)."""
        if cmd.verb not in draw.ALL_DRAW_VERBS:
            return False
        timing.extra["draw_checked"] = True
        why = self._draw_refusal(cmd)
        if why is None:
            return False
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        self.confirmed.append(f"{cmd.as_written} (not drawn: {why})")
        self.feedback.append(f"{cmd.as_written} not drawn: {why}")
        self.print(f"  NOT DRAWN {cmd.raw}: {why}")
        self._log("draw_refused", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def _draw_refusal(self, cmd: Command) -> str | None:
        """Why a draw line may not go out (capability, limits), or None."""
        if not self.cfg.draw and not draw.is_legacy(cmd):
            return (
                "this client cannot draw that; use say, point, or plain circle, arrow and highlight "
                "lines without labels, ids or options"
            )
        return self.draw_budget.check(cmd, self.clock.now())

    def draw_event(self, kind: str, ids: list[str] | None = None, by: str = "user") -> None:
        """The client reported something about the drawings (`draw.event`)."""
        if kind == "cleared":
            self.draw_budget.cleared()
        elif kind == "dismissed":
            self.draw_budget.dismissed(ids or [])
        line = draw.feedback_line(kind, ids, by)
        # The same news twice tells the model nothing new (a drawing that
        # settled twice, a repeated pause): keep the first copy.
        if line not in self.feedback:
            self.feedback.append(line)

    def _hit(self, x: int, y: int) -> dict | None:
        """The smallest element of this turn's table under a point, or None."""
        table = self.table
        if table is None:
            return None
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        return min(hits, key=lambda h: (h[0], h[1]))[2] if hits else None

    def _under(self, cmd: Command) -> str:
        """For a pixel click, the smallest element of this turn's table under
        the point (`button "Delete selected"`); "" when there is no table, no
        element there, or the command is not a click."""
        if cmd.verb not in ("click", "double") or "x" not in cmd.args:
            return ""
        el = self._hit(cmd.args["x"], cmd.args["y"])
        return element_describe(el) if el else ""

    def client_focus(self) -> dict | None:
        """The element with keyboard focus as the client last reported it
        (client.state `ax_focus`), as an element dict; None here."""
        return None

    def _note_focus_moved(self) -> None:
        """A line that may have moved keyboard focus just ran: older focus
        reports from the client no longer count."""
        self._focus_moved_t = time.monotonic()

    def _focused(self) -> list[dict]:
        """What Space or Return would press: the brain's planned focus and,
        unless a line planned since may have moved focus, the client's report
        when it is newer than the last line that did. Both are checked: a
        fresh report of button "Delete selected" asks even when an earlier
        turn planned focus on a text field. [] when neither can be named
        (the gate then asks)."""
        out = [self._focus] if self._focus is not None else []
        if not self._client_stale and (f := self.client_focus()):
            out.append(f)
        return out

    def _plan(self, cmd: Command) -> dict:
        """What the safety gate needs about where a line lands, as
        `gate.assess` keywords. Call once per command in command order: it
        also advances the planned pointer, keyboard focus and held keys,
        which streamed lines are assessed against before the earlier lines
        have run.

        targets:
        - click / double: the element under the point; drag: under the drop.
        - hold mouse / release mouse: the element under the pointer (the last
          point a line moved it to), since a button fires where it is
          released.
        - press or hold of Space or Return, and typing a space or line break:
          the focused element (`_focused`).
        held: keys a `hold` line before this one keeps down, so `hold cmd`
        then `press return` is checked as Cmd+Return."""
        v, a = cmd.verb, cmd.args
        held = frozenset(self._planned_held)
        out: list[dict | None] = []
        focus_key = (v == "press" and bool(set(a["keys"]) & FOCUS_KEYS)) or (v == "hold" and a.get("key") in FOCUS_KEYS)
        if v in ("click", "double") and "x" in a:
            out.append(self._hit(a["x"], a["y"]))
        elif v == "drag":
            out.append(self._hit(a["x2"], a["y2"]))
        elif (
            v in ("hold", "release")
            and (a.get("key") == "mouse" or (a.get("key") == "all" and "mouse" in self._planned_held))
            and self._pointer_at is not None
        ):
            out.append(self._hit(*self._pointer_at))
        elif focus_key or (v == "type" and any(c in a["text"] for c in " \n\r")):
            out += self._focused()
        targets = [e for e in out if e]
        # Planned state after this line.
        if v in ("move", "click", "double", "scroll") and "x" in a:
            self._pointer_at = (a["x"], a["y"])
        elif v == "drag":
            self._pointer_at = (a["x2"], a["y2"])
        if v == "hold" and a.get("key") == "mouse":
            self._hold_points[id(cmd)] = self._pointer_at
            self._planned_held.add("mouse")
        elif v == "hold":
            self._planned_held.add(a["key"])
        elif v == "release" and a.get("key") == "all":
            self._planned_held.clear()
        elif v == "release":
            self._planned_held.discard(a["key"])
        if moves_focus(cmd):
            self._client_stale = True
            if v in ("el_type", "type") and leaves_field_at(a["text"]) >= 0:
                # A typed Tab, backtab or Escape (any control character but a
                # line break) can move focus to a control the brain cannot
                # name: the next Space, Return or spaced text asks.
                self._focus = None
            elif v in ("el_focus", "el_type"):
                self._focus = a.get("element")
            elif v == "type":
                pass  # typing stays in the focused element
            elif v in ("el_press", "click", "double") or focus_key:
                # A text field keeps focus once clicked; a button may open a
                # dialog whose default button takes it.
                el = a.get("element") if v == "el_press" else (targets[0] if targets else None)
                self._focus = el if el and el.get("role") in TEXT_ROLES else None
            else:
                self._focus = None
        return {"targets": targets, "held": held}

    async def _let_go_before_exit(self, why: str) -> None:
        """A run is ending (done, early done, max turns, timeout, an
        interrupt, an error or a cancel) with the mouse button still down.
        Letting go where the pointer is would fire the control under it: move
        back to where the button went down and let go there first, even after
        a stop. Best effort: if the move does not run, the button stays down."""
        if self._held_at is None:
            return
        frame = self.ring.newest()
        release = parse_line("release mouse")
        if frame is None or not isinstance(release, Command):
            return
        now = self.clock.now()
        timing = ActionTiming(0, 0, f"release mouse  [{why}]", frame.t, now, now, now, now)
        self._releasing = True
        try:
            await self._release_where_pressed(release, timing, frame)
        finally:
            self._releasing = False

    async def _let_go_bounded(self, why: str) -> None:
        """`_let_go_before_exit` within LET_GO_TIMEOUT_S, for a run or a
        batch that is ending on an error, a cancel or a closed connection.
        When the move back stalls (a slow client), the release still goes
        out after it: the client runs lines in order, so it lets go where the
        move left the pointer, not over the control the drag ended on."""
        try:
            await asyncio.wait_for(self._let_go_before_exit(why), LET_GO_TIMEOUT_S)
        except BaseException:
            pass  # best effort; held input is released after this either way
        if self._moving_back:
            self._moving_back = False
            try:
                await asyncio.wait_for(self._release_after_stalled_move(), 1)
            except BaseException:
                pass

    async def _release_after_stalled_move(self) -> None:
        """Send `release mouse` without waiting for it to run. Commands run
        in this process here, so a move back cannot stall: nothing to do."""

    async def _release_where_pressed(self, release: Command, timing: ActionTiming, frame: Frame) -> None:
        """A refused `release mouse` still leaves the button down, and letting
        go where the pointer is (Stop and Esc twice release every held
        button) would fire the control under it. Move back to where the
        button went down and let go there, only once the move ran: dragging
        off a control before letting go cancels it. Both lines skip the gate:
        they undo a press the gate allowed."""
        at, self._held_at = self._held_at, None
        if at is None:
            return
        back = parse_line(f"move {at[0]} {at[1]}", width=frame.width, height=frame.height)
        if not isinstance(back, Command):
            return
        self._pointer_at = at
        for c in (back, release):
            done = asyncio.get_running_loop().create_future()
            done.set_result(Verdict("allow", "release where pressed (the release was refused)"))
            now = self.clock.now()
            t = ActionTiming(
                timing.turn, timing.index, f"{c.raw}  [release where pressed]", timing.frame_t, now, now, now, now
            )
            self._moving_back = c is back  # stays set if the move stalls and is cancelled
            await self._dispatch(c, t, frame, done)
            self._moving_back = False
            ran = (
                self.timings
                and self.timings[-1] is t
                and t.extra.get("verdict") == "allow"
                and not t.extra.get("error")
            )
            if not ran:
                # Not let go here, where the drag got to: releasing held
                # input (the executor, or the client's own stop) takes the
                # button back to where it went down first.
                self.print(f"  {c.raw} did not run: held input is let go where the button went down")
                return

    def _snap(self, cmd: Command) -> Command:
        """`point X Y` on an element of this turn's table becomes `point #N`:
        the client then flies to the element's exact frame (re-read when it
        runs) instead of the model's pixel guess. The smallest element under
        the point wins; with none, the pixel point stays."""
        table = self.table
        if table is None or cmd.verb != "point_at":
            return cmd
        x, y = cmd.args["x"], cmd.args["y"]
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        if not hits:
            return cmd
        _, n, el = min(hits, key=lambda h: (h[0], h[1]))
        label = cmd.args.get("label") or element_name(el)[:MAX_LABEL_CHARS]
        line = f"point #{n}" + (f" {quote(cmd.args['label'])}" if cmd.args.get("label") else "")
        return Command(
            "el_point",
            {"el": n, "element": el, "table": table.table, "label": label},
            line,
            cmd.index,
            source=cmd.as_written,
        )

    @staticmethod
    def _yes_answer(answer: str | bool) -> bool:
        if answer is True:
            return True
        if answer is False:
            return False
        if isinstance(answer, str):
            s = answer.strip().lower().rstrip(".!?")
            return s in YES_WORDS or s.startswith("yes ")
        return False

    def _candidate_point(self, cmd: Command, frame: Frame | None) -> Command | None:
        """The visual point for a low-confidence target, from the resolved
        candidate or the acting command itself."""
        if self.target_candidate is not None:
            return self.target_candidate
        if cmd.verb in {"el_press", "el_type", "el_focus", "el_point"} and isinstance(cmd.args.get("element"), dict):
            el = cmd.args["element"]
            n = cmd.args.get("el")
            if n is None:
                return None
            label = self.target_label or element_name(el)[:MAX_LABEL_CHARS]
            raw = f"point #{n}" + (f" {quote(label)}" if label else "")
            return Command("el_point", {"el": n, "element": el, "table": cmd.args.get("table"), "label": label}, raw,
                           cmd.index)
        x = cmd.args.get("x", cmd.args.get("x1"))
        y = cmd.args.get("y", cmd.args.get("y1"))
        if x is not None and y is not None:
            label = self.target_label or ""
            raw = f"point {x} {y}" + (f" {quote(label)}" if label else "")
            return Command("point_at", {"x": x, "y": y, "label": label}, raw, cmd.index)
        if frame is not None:
            label = self.target_label or ""
            raw = f"point {frame.width // 2} {frame.height // 2}" + (f" {quote(label)}" if label else "")
            return Command("point_at", {"x": frame.width // 2, "y": frame.height // 2, "label": label}, raw, cmd.index)
        return None

    async def _present_question(self, question: str, point_cmd: Command | None, frame: Frame | None) -> None:
        """Point at the candidate and ask the question (non-mutating)."""
        if point_cmd is not None:
            if point_cmd.verb == "point_at":
                point_cmd = self._snap(point_cmd)
            try:
                await self.executor.execute(point_cmd, frame)
            except Exception:
                pass
        self.print(f'say: "{question}"')
        self.said.append(question)
        say_cmd = Command("say", {"text": question}, f"say {quote(question)}")
        try:
            await self.executor.execute(say_cmd, frame)
        except Exception:
            pass

    def _stop_without_asking(self, timing, assessment=None):
        """Leave no pending action for a subsequent utterance to approve."""
        if assessment is not None:
            assessment.cancel()
        timing.extra.update(verdict="deny", error="uncertain_target")
        self._finish_timing(timing)
        self.killswitch.trigger("Цель неясна. Действие отменено." if self.cfg.russian_replies
                                else "Unclear target. Action cancelled.")

    async def _ask_target(
        self,
        cmd: Command,
        timing: ActionTiming,
        frame: Frame,
        assessment: asyncio.Task | None,
        confidence: float,
        candidate: Command | None,
        label: str,
        source: str,
    ) -> None:
        if assessment is not None:
            assessment.cancel()
        question = f"Этот элемент? Уверенность {round(confidence * 100)}%." if self.cfg.russian_replies else f"This one? I'm about {round(confidence * 100)}% sure."
        pending = PendingClarification(cmd, timing, frame, confidence, question, candidate)
        self.pending_clarification = pending
        await self._present_question(question, candidate, frame)
        if self.clarify is None:
            timing.extra["clarification"] = "asked"
            self._finish_timing(timing)
            self._clarification_asked = True
            return
        self._clarification_asked = True
        try:
            answer = self.clarify(cmd, confidence, question)
            if inspect.isawaitable(answer):
                answer = await answer
        except Exception:
            answer = False
        self.pending_clarification = None
        self._clarification_asked = False
        if self._yes_answer(answer):
            timing.extra.pop("clarification", None)
            await self._run_act(cmd, timing, frame, None)
            return
        timing.extra["clarification"] = "no"
        timing.dispatched_t = None
        self.feedback.append(self._no_feedback(answer))
        self._finish_timing(timing)
        self._clarification_no = True

    @staticmethod
    def _no_feedback(answer: str | bool) -> str:
        message = "User said no to the candidate target; replan and pick another target."
        if isinstance(answer, str):
            text = answer.strip()
            if text and text.lower() not in NO_WORDS:
                message += f" The user said: {text!r}."
        return message

    async def _before_execute(self, cmd: Command, timing: ActionTiming) -> None:
        """Hook: SessionBrain assigns a command id and starts the safety event."""

    async def _after_execute(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hook: SessionBrain reports clocks and handles failed commands."""

    async def _run_act(
        self,
        cmd: Command,
        timing: ActionTiming,
        frame: Frame,
        assessment: asyncio.Task | None,
    ) -> None:
        if (self.killswitch.stopped or self.interrupted.is_set()) and not self._releasing:
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            self._finish_timing(timing)
            return
        await self._before_execute(cmd, timing)
        if assessment is None:
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            assessment = asyncio.ensure_future(self.gate.assess(cmd, frame, context, **self._plan(cmd)))
        mouse = cmd.verb in ("hold", "release") and cmd.args.get("key") == "mouse"
        hold_at = self._hold_points.pop(id(cmd), None) if mouse and cmd.verb == "hold" else None
        if mouse and cmd.verb == "hold" and hold_at is None:
            # With no known point, a refused release could not move back to
            # where the button went down: refuse the hold instead.
            assessment.cancel()
            verdict = Verdict("deny", "hold mouse needs a move or click first, so a refused release can let go safely")
            self.feedback.append(
                f"{cmd.as_written} refused: move the pointer to the start point first (move X Y), then hold mouse."
            )
        else:
            verdict = await self.gate.finalize(cmd, await assessment)
        timing.extra["verdict"] = verdict.action
        if verdict.fast:
            timing.extra["risk_backend"] = verdict.backend
        if verdict.risk is not None:
            timing.extra["risk"] = round(verdict.risk, 3)
            timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
            timing.extra["risk_backend"] = verdict.backend
        if verdict.action == "deny":
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)
            timing.dispatched_t = self.clock.now()
            self.confirmed.append(f"{cmd.as_written} (denied: {verdict.reason})")
            self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
            self._finish_timing(timing)
            lets_go = cmd.verb == "release" and (
                cmd.args.get("key") == "mouse" or (cmd.args.get("key") == "all" and self._held_at is not None)
            )
            if lets_go:
                await self._release_where_pressed(cmd, timing, frame)
            elif mouse and cmd.verb == "hold":
                self._planned_held.discard("mouse")  # the button never went down
            self._not_run(cmd)  # the planned focus never happened
            self._stop_on_refused(cmd, f"{cmd.verb} denied")  # after the let-go above, which a stop would skip
            await self._after_execute(cmd, timing, frame)
            return
        res = await self.executor.execute(cmd, frame)
        if cmd.verb in ELEMENT_REF_VERBS and res.error is None:
            self._remember_element(cmd.args.get("el"))
        timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
        if moves_focus(cmd):
            self._note_focus_moved()
        if mouse and res.error is None:
            self._held_at = hold_at if cmd.verb == "hold" else None
        elif cmd.verb == "release" and cmd.args.get("key") == "all" and res.error is None:
            self._held_at = None
        if cmd.verb in MUTATING:
            self._last_dispatch_t = timing.dispatched_t
        status = "ok" if res.error is None else f"error: {res.error}"
        if self.cfg.dry_run and res.events:
            status = "ok, simulated"
        if verdict.action == "confirm":
            status += ", would ask user" if self.cfg.dry_run else ""
        self.confirmed.append(f"{cmd.as_written} ({status})")
        self._report(cmd, res.events, verdict, timing)
        if cmd.verb == "open" and res.error is None:
            self._opened = cmd.args["text"]
        if res.error:
            timing.extra["error"] = res.error
            self._not_run(cmd)
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)  # not on screen: its kept slot is free
            self.feedback.append(f"{cmd.as_written} failed: {res.error}")
            self._stop_on_refused(cmd, f"{cmd.verb} failed: {res.error}")
        self._finish_timing(timing)
        await self._after_execute(cmd, timing, frame)

    async def _dispatch(
        self, cmd: Command, timing: ActionTiming, frame: Frame, assessment: asyncio.Task | None = None
    ) -> None:
        if (self.killswitch.stopped or self.interrupted.is_set()) and not self._releasing:
            self._not_run(cmd)
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            return
        if self._clarification_asked or self._clarification_no:
            if assessment is not None:
                assessment.cancel()
            return
        self._turn_verbs.add(cmd.verb)
        if self.refuses(cmd):
            self._refuse(cmd, timing, assessment)
            return
        if "draw_checked" not in timing.extra and self.refuses_draw(cmd, timing, assessment):
            return
        if cmd.verb in MUTATING and self._repeats(cmd):
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self._before_execute(cmd, timing)
            # Close the client's pending check without asking or posting the action.
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._repeat_blocked.append("type [redacted]" if cmd.verb in ("type", "el_type") else cmd.as_written)
            self.confirmed.append(f"{cmd.as_written} (skipped: the same action already ran in the last two turns)")
            self.print(f"  SKIPPED {cmd.raw}: repeated")
            self._log("repeat_skipped", line=cmd.raw)
            self._finish_timing(timing)
            await self._after_execute(cmd, timing, frame)
            return
        self._showed = True
        if cmd.verb == "inspect":
            self._inspected = True
        cmd = self._snap(cmd)
        if cmd.verb == "point":
            if assessment is not None:
                assessment.cancel()  # each line the pointer returns is gated on its own
            await self._point(cmd, timing, frame)
            if timing.extra.get("error"):
                # The intended target may not have focus. Skip queued keys and
                # done, and let the planner see the failure before checking completion.
                self._refused_turn = True
                self._turn_mutated = False
            return
        if (not self.gate.confirmations and not self.cfg.guide and cmd.verb in ("say", "done")
                and re.search(r"[?？؟](?:\s|$)", cmd.args.get("text", ""))):
            self._stop_without_asking(timing, assessment)
            return
        if cmd.verb == "note":
            self.tasks.note(cmd.args["text"])
        elif cmd.verb == "task":
            self._task_cmd(cmd)
        elif (cmd.verb == "say" and self.cfg.review_actions and self._last_dispatch_t is not None
              and not cmd.args["text"].rstrip().endswith(("?", "？"))):
            # An affirmative report after an action needs the same verification
            # as done. Do not speak it until the result has been checked.
            self._done_summary = cmd.args["text"] or "done"
            if assessment is not None:
                assessment.cancel()
            return
        elif cmd.verb == "say":
            self.print(f'say: "{cmd.args["text"]}"')
            self.said.append(cmd.args["text"])
        elif cmd.verb in ("answer", "el_answer"):
            self.print(f"answer: {len(cmd.args['text'])} chars")
            self.said.append(cmd.args["text"])
        elif cmd.verb == "inspect":
            self._inspect(cmd, frame)
        elif cmd.verb == "done":
            self._done_summary = cmd.args["text"] or "done"

        if cmd.verb in TARGET_ACTING_VERBS and not self._in_pointer:
            if self.target_confidence is None and self.cfg.act_min_confidence > 0:
                await self._resolve_ambiguous_target(cmd, frame)
            if self.target_confidence is not None:
                confidence = self.target_confidence
                candidate = self.target_candidate
                label = self.target_label
                source = self.target_source
                if candidate is not None and candidate.verb == "point_at":
                    candidate = self._snap(candidate)
                elif candidate is None:
                    candidate = self._candidate_point(cmd, frame)
                low = self.cfg.act_min_confidence > 0 and confidence < self.cfg.act_min_confidence
                timing.extra["confidence"] = confidence
                self._log("target_confidence", confidence=confidence, line=cmd.raw, candidate=label,
                          source=source, asked=low and self.gate.confirmations)
                self.target_confidence = None
                self.target_candidate = None
                self.target_label = ""
                self.target_source = ""
                if low and not self.gate.confirmations:
                    self._stop_without_asking(timing, assessment)
                    return
                if low:
                    await self._ask_target(cmd, timing, frame, assessment, confidence, candidate, label, source)
                    return
        await self._run_act(cmd, timing, frame, assessment)

    async def _run_pending_lines(self, pending: PendingClarification) -> None:
        frame = self.ring.newest() or pending.frame
        if frame is None:
            return
        for line in pending.lines:
            sub = parse_line(line, width=frame.width, height=frame.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                continue
            now = self.clock.now()
            t = ActionTiming(pending.timing.turn, pending.timing.index, line, frame.t, now, now, now, now)
            t.extra["confidence"] = pending.confidence
            if self.refuses(sub):
                self._refuse(sub, t, None)
                continue
            await self._run_act(sub, t, frame, None)

    async def answer_clarification(self, answer: str | bool) -> str:
        """Resolve a pending low-confidence question.

        "yes" runs the original command through the safety gate; anything else
        does not execute it and asks the planner to replan.
        """
        pending = self.pending_clarification
        if pending is None:
            return "none"
        self.pending_clarification = None
        self._clarification_asked = False
        if self._yes_answer(answer):
            frame = self.ring.newest() or pending.frame
            pending.timing.extra.pop("clarification", None)
            if pending.command is not None:
                await self._run_act(pending.command, pending.timing, frame, None)
            elif pending.lines:
                await self._run_pending_lines(pending)
            return "yes"
        pending.timing.extra["clarification"] = "no"
        self.feedback.append(self._no_feedback(answer))
        self._finish_timing(pending.timing)
        self._clarification_no = True
        return "no"

    def _stop_on_refused(self, cmd: Command, why: str) -> None:
        # A release counts too: a declined `release mouse` lets go where the
        # button went down, not where the plan dropped it.
        if self.stops_on_refused_line and (cmd.verb in MUTATING or cmd.verb == "release"):
            self.killswitch.trigger(why)

    async def _point(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hand one instruction to the pointer lane; gate and run each line it returns."""
        timing.extra["verdict"] = "allow"
        if self.pointer is None:
            timing.dispatched_t = self.clock.now()
            timing.extra["error"] = "no_pointer"
            self.confirmed.append(f"{cmd.raw} (error: no pointer lane)")
            self.feedback.append(
                "point is unavailable here: it needs FREEFALL_POINTER and a client with a target app. "
                "Use click/move/scroll lines instead."
            )
            self._finish_timing(timing)
            return
        sub_index = 0
        sub_any = False

        async def dispatch(line: str) -> bool:
            nonlocal sub_index, sub_any
            if self.killswitch.stopped or self.interrupted.is_set():
                return False
            f = self.ring.newest() or frame
            sub = parse_line(line, width=f.width, height=f.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                return False
            sub_index += 1
            sub_any = True
            now = self.clock.now()
            t = ActionTiming(timing.turn, timing.index, f"{line}  [point {sub_index}]", f.t, now, now, now, now)
            self.print(f"  point -> {line}")
            try:
                await self._dispatch(sub, t, f)
            except Exception:
                # The pointer lane may swallow it (Dexter's sender does): a
                # line that raised is a failed line, so the run stops.
                if self.stops_on_refused_line:
                    self.killswitch.trigger(f"{line} inside {cmd.raw} failed with an error")
                raise
            last = self.timings[-1] if self.timings else None
            ok = last is t and t.extra.get("verdict") != "deny" and not t.extra.get("error")
            if not ok and self.stops_on_refused_line:
                self.killswitch.trigger(f"{line} inside {cmd.raw} was denied or failed")
            return ok

        instruction = cmd.args["text"]
        self.print(f"point: {instruction!r} -> {self.pointer.name}")
        self._in_pointer = True
        try:
            result = await self.pointer.point(
                instruction,
                frames=self.ring,
                dispatch=dispatch,
                should_stop=lambda: self.killswitch.stopped or self.interrupted.is_set(),
                stop_after_press=self.cfg.dry_run,
            )
        finally:
            self._in_pointer = False
        timing.dispatched_t = self.clock.now()
        confidence = getattr(result, "confidence", None)
        if confidence is not None:
            confidence = max(0.0, min(1.0, float(confidence)))
            timing.extra["confidence"] = confidence
            self._log("target_confidence", confidence=confidence, line=cmd.raw, candidate=instruction,
                      source="pointer", asked=self.gate.confirmations and self.cfg.act_min_confidence > 0 and confidence < self.cfg.act_min_confidence)
            for t in self.timings:
                if t is not timing and t.turn == timing.turn and t.index == timing.index and "confidence" not in t.extra:
                    t.extra["confidence"] = confidence
            low = self.cfg.act_min_confidence > 0 and confidence < self.cfg.act_min_confidence
            if low and not sub_any and result.lines:
                if not self.gate.confirmations:
                    self._stop_without_asking(timing)
                    return
                question = f"Этот элемент? Уверенность {round(confidence * 100)}%." if self.cfg.russian_replies else f"This one? I'm about {round(confidence * 100)}% sure."
                candidate = None
                for line in result.lines:
                    p = parse_line(line, width=frame.width, height=frame.height)
                    if isinstance(p, Command):
                        x = p.args.get("x", p.args.get("x1"))
                        y = p.args.get("y", p.args.get("y1"))
                        if x is not None and y is not None:
                            candidate = Command("point_at", {"x": x, "y": y, "label": instruction[:MAX_LABEL_CHARS]},
                                                f"point {x} {y} {quote(instruction[:MAX_LABEL_CHARS])}")
                            break
                if candidate is None and result.capture is not None:
                    cap = result.capture
                    x, y = cap.x + cap.w // 2, cap.y + cap.h // 2
                    label = instruction[:MAX_LABEL_CHARS]
                    candidate = Command("point_at", {"x": x, "y": y, "label": label},
                                        f"point {x} {y} {quote(label)}")
                if candidate is None:
                    label = instruction[:MAX_LABEL_CHARS]
                    x, y = frame.width // 2, frame.height // 2
                    candidate = Command("point_at", {"x": x, "y": y, "label": label},
                                        f"point {x} {y} {quote(label)}")
                pending = PendingClarification(None, timing, frame, confidence, question, candidate, list(result.lines))
                self.pending_clarification = pending
                await self._present_question(question, candidate, frame)
                if self.clarify is None:
                    timing.extra["clarification"] = "asked"
                    self._finish_timing(timing)
                    self._clarification_asked = True
                else:
                    self._clarification_asked = True
                    try:
                        answer = self.clarify(cmd, confidence, question)
                        if inspect.isawaitable(answer):
                            answer = await answer
                    except Exception:
                        answer = False
                    self.pending_clarification = None
                    self._clarification_asked = False
                    if self._yes_answer(answer):
                        timing.extra.pop("clarification", None)
                        await self._run_pending_lines(pending)
                        self._finish_timing(timing)
                    else:
                        timing.extra["clarification"] = "no"
                        timing.dispatched_t = None
                        self.feedback.append(self._no_feedback(answer))
                        self._finish_timing(timing)
                        self._clarification_no = True
                self._log("point", instruction=instruction, status=result.status, detail=result.detail,
                          steps=result.steps, step_ms=[round(v, 1) for v in result.step_ms],
                          inference_ms=[round(v, 1) for v in result.inference_ms],
                          setup_ms=round(result.setup_ms, 1), first_press_ms=result.first_press_ms, lines=result.lines)
                self.last_point = result
                return
        summary = result.summary()
        self.print(f"  {summary}")
        self.confirmed.append(f"{cmd.raw} ({summary})")
        if result.status not in ("done", "pressed"):
            self.feedback.append(f"{cmd.raw} ended: {result.status} {result.detail}".strip())
            timing.extra["error"] = f"point_{result.status}"
            # Respect a pointer stop (e.g. its press limit). A user interruption
            # or recoverable client refusal already has its own recovery path.
            if result.status == "stopped" and not self.interrupted.is_set() and not self._refused_turn:
                self.killswitch.trigger("pointer stopped")
        self._log(
            "point",
            instruction=instruction,
            status=result.status,
            detail=result.detail,
            steps=result.steps,
            step_ms=[round(v, 1) for v in result.step_ms],
            inference_ms=[round(v, 1) for v in result.inference_ms],
            setup_ms=round(result.setup_ms, 1),
            first_press_ms=result.first_press_ms,
            lines=result.lines,
        )
        self.last_point = result
        self._finish_timing(timing)

    def _report(self, cmd: Command, events: list[OSEvent], verdict: Verdict, timing: ActionTiming) -> None:
        gate = verdict.action
        if verdict.risk is not None:
            gate += f" risk={verdict.risk:.2f} ({verdict.backend}, {verdict.decision_ms:.0f} ms)"
        if verdict.fast or verdict.action == "confirm":
            gate += f" [{verdict.reason}]"
        evs = " ".join(e.describe() for e in events if e.kind != "sleep")
        if self.cfg.show_events and evs:
            prefix = "would post" if self.cfg.dry_run else "posted"
            self.print(f"  {prefix}: {evs}")
        self.print(f"  gate: {gate} | {timing.format()}")

    def _finish_timing(self, timing: ActionTiming) -> None:
        if not any(t is timing for t in self.timings):
            self.timings.append(timing)

    def _task_cmd(self, cmd: Command) -> None:
        op = cmd.args["op"]
        if op == "add":
            t = self.tasks.add(cmd.args["text"])
            self.feedback.append(f"task #{t.id} added ({t.status})")
        elif op == "activate":
            ok = self.tasks.activate(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'activated' if ok else 'not found'}")
        elif op == "done":
            ok = self.tasks.done(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'done' if ok else 'not found'}")

    def _inspect(self, cmd: Command, frame: Frame) -> None:
        """Crop the region from the newest frame for the next turn, plus AX info."""
        from io import BytesIO

        from PIL import Image

        a = cmd.args
        left, top = max(0, a["x"]), max(0, a["y"])
        right, bottom = min(frame.width, a["x"] + a["w"]), min(frame.height, a["y"] + a["h"])
        if right <= left or bottom <= top:
            self.feedback.append("inspect failed: region outside the screenshot")
            return
        box = (left, top, right, bottom)
        try:
            img = Image.open(BytesIO(frame.jpeg))
            crop = img.crop(box)
            scale = min(4.0, 640 / max(crop.width, crop.height, 1))
            if scale > 1:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            buf = BytesIO()
            crop.convert("RGB").save(buf, "JPEG", quality=80)
            self.extra_images.append(
                Frame(jpeg=buf.getvalue(), width=crop.width, height=crop.height, t=frame.t, label=f"inspect {box}")
            )
        except Exception as exc:
            self.feedback.append(f"inspect failed: {exc}")
            return
        if self.ax_chain and frame.display is not None:
            # The right and bottom edges are exclusive. Mapping uses pixel centers.
            gx, gy = Mapping.for_frame(frame).to_global((left + right - 1) / 2, (top + bottom - 1) / 2)
            try:
                chain = self.ax_chain(gx, gy)
            except Exception:
                chain = []
            if chain:
                self.feedback.append(f"AX at inspect {box} center: " + " < ".join(e.label() for e in chain[:3]))

    # -------------------------------------------------------------- app watch
    async def _watch_app_response(self, timing: ActionTiming) -> None:
        if timing.dispatched_t is None:
            return
        f = await self.ring.wait_change_after(timing.dispatched_t, self.cfg.app_response_timeout_s)
        if f is not None:
            timing.app_response_t = f.t
            timing.extra["app_frame_seq"] = f.seq

    # ------------------------------------------------------------------- turn
    def turn_hints(self) -> list[str]:
        return self.hints

    async def _plan_stream(self, messages, images, frame):
        async for chunk in self.provider.stream(messages, images=images, max_tokens=self.cfg.max_tokens):
            yield chunk

    async def _turn(self, turn: int) -> tuple[int, bool]:
        """Run one planner turn. Returns (#commands, stopped_early)."""
        frames = self.ring.latest(self.cfg.frames_per_turn)
        frame = frames[-1]
        self.draw_budget.new_turn()
        # The element table read for this frame (the client sends it just
        # after the frame); none when the client sends no tables or its newest
        # one is for another frame size.
        previous_table = self.table
        self.table = None
        if self.elements:
            options = {"timeout": 0.9} if self.cfg.review_actions else {}
            self.table = await self.elements.wait_for(frame.seq, frame.width, frame.height, **options)
            if self.cfg.review_actions and self.table and self.table.frame_seq < frame.seq:
                self.table = None
        if previous_table and (not self.table or previous_table.table != self.table.table):
            self.recent_elements.clear()
        # A new turn: lines that move focus have run, and client_focus() reads
        # their time against the client's reports instead.
        self._client_stale = False
        self._planned_held = set(self.gate.held)
        table = self.table
        # Marks are only explained when the client says this frame carries them
        # and there is an element table for the model to match them to.
        marks = bool(table) and frame.meta.get("marks") is True
        request_t = self.clock.now()
        obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
        # feedback clock: this request includes the frames that showed earlier effects
        for t in self.timings:
            if (
                t.app_response_t is not None
                and t.feedback_t is None
                and t.extra.get("app_frame_seq", 1 << 30) <= frame.seq
            ):
                t.feedback_t = request_t
        if self.extra_images:
            # The number of full screenshots is only known on this turn.
            zooms = ". ".join(
                f"Image {i} shows {crop.label}" for i, crop in enumerate(self.extra_images, len(frames) + 1)
            )
            self.feedback.append(
                f"Use image {len(frames)} for screen coordinates. "
                f"Zooms from the previous turn use pixel bounds (left, top, right, bottom). {zooms}."
            )
        cursor_px = self._cursor_px(frame)
        a = self.tasks.active()
        notes = self.tasks.notes(a.id if a else None)
        if table:
            query = self.task + ("\n" + notes[-1] if notes else "")
            selected, dropped = table.select(
                query,
                budget=self.cfg.element_budget,
                focused=self.focused_element(),
                recent=self.recent_elements,
            )
            element_lines = table.format_lines(selected, self.space)
            kept = len(selected)
        else:
            element_lines, kept, dropped = None, 0, 0
        hints = self.turn_hints()
        parts = dict(
            task=self.task,
            frame=frame,
            turn=turn,
            max_turns=self.cfg.max_turns + getattr(self, "_replans", 0),
            held=self.executor.held.describe(),
            confirmed=self.confirmed,
            feedback=self.feedback,
            tasks_summary=self.tasks.summary(),
            notes=notes,
            transcript=self.transcript,
            cursor_px=cursor_px,
            hints=hints,
            dry_run=self.cfg.dry_run,
            space=self.space,
            elements=element_lines,
            elements_truncated=bool(table and (table.truncated or dropped > 0)),
            guide=self.cfg.guide,
            marks=marks,
            app_notes=self.app_notes.for_app(self.notes_app()) if self.app_notes else None,
        )
        context = build_context(**parts)
        # Private hints (the user's memory) and per-app notes reach the model but never the run log.
        logged = build_context(
            **{**parts, "hints": [h for h in hints if h not in self.private_hints], "app_notes": None}
        )
        self.feedback = []
        images = list(frames) + self.extra_images
        self.extra_images = []
        prompt = system_prompt(
            self.space,
            pointer=self.pointer is not None and not self.cfg.guide,
            elements=bool(table),
            guide=self.cfg.guide,
            marks=marks,
            platform=self.cfg.platform,
            language=self.cfg.language,
            app_client=self.cfg.app_client,
            draw=self.cfg.draw,
            draw_visible=self.cfg.draw_visible,
        )
        if self.cfg.app_client and not (self.cfg.guide or self.cfg.background or self.cfg.dry_run):
            prompt += (
                '\nCheck the foreground application and visible controls against the user request first. '
                'If another app is required, output only open "Exact app name" and wait for a fresh frame. '
                'If the intended app or target is ambiguous, ask with say. '
                'For a set of items, identify each match from visible evidence. Perform one change, '
                'then check its effect and locate the remaining matches again as they may have moved. '
                'Do not repeat an action that had no effect or reversed progress. '
                'Use only shortcuts whose effect you know in the active app.'
            )
        if not self.cfg.guide and getattr(self.pointer, "name", "") == "deixis:local":
            prompt += (
                '\nLocal Deixis is active. For a visible tab, sidebar row, button or other labeled control '
                'without an element ID, always output point "Click the <label> <control> in the <location>" '
                'instead of numeric click coordinates. Describe the target in English and keep the visible label verbatim. '
                'Use one point command and wait for the next screenshot before deciding if the task is done.'
            )
        if not self.gate.confirmations and not self.cfg.guide:
            context += (
                "\nConfirmations are off. Never ask the user for approval or clarification. "
                "When blocked or unsure, stop and state the problem briefly without a question. "
                "Do not guess or assume consent."
            )
        if self.cfg.review_actions:
            if self.gate.confirmations:
                context += "\nAsk which application to use if ambiguous. Ask a question with say when blocked."
            context += (
                "\nChoose one next step only. If there is no explicit request to act, respond with say only. "
                "Do not assume an application when the task is ambiguous and the target is not visible. "
                "Acknowledge uncertainty about prior activity if no history is available. "
                "Activating or selecting an item is not the same as performing an operation on it. Prefer its own action button. "
                "If that button is missing from the list, use point on the visible control or a verified shortcut after selection. "
                "When removing several items, remember their original labels, work from the last item backwards "
                "and read the new IDs after each change. Never reuse old positions or IDs after layout changes. "
                "An accepted click is not evidence of success. After acting, use done only for a visible result, "
                "or use say when blocked. Never announce success before verification."
            )
        if len(images) > len(frames) and not self.cfg.guide:
            prompt = "\n".join(line for line in prompt.splitlines() if not line.startswith("inspect "))
            context += (
                "\nThe requested zoom is already attached. No further inspect commands this turn. "
                'If the visible goal is satisfied output only done "<verified result>". '
                'If unsure, output only say "<what you verified and a question>". '
                "Otherwise act on the next verified target. Never guess."
            )
        if self.cfg.russian_replies:
            prompt += ("\nUse Russian for spoken replies and summaries (say and done), unless the user "
                       "requests another language. Keep all command verbs in English and preserve literal input.")
        messages = [Message("system", prompt), Message("user", context)]
        self.print(
            f"turn {turn}: frame #{frame.seq} age {1000 * (request_t - obs_t):.0f} ms, "
            f"{frame.width}x{frame.height}, {len(frame.jpeg) // 1024} KB -> {self.provider.name}"
        )
        self._log(
            "turn",
            turn=turn,
            frame_seq=frame.seq,
            frame_t=frame.t,
            request_t=request_t,
            context=logged,
            elements=len(table) if table else 0, elements_kept=kept, elements_dropped=dropped,
        )

        parser = LineParser(width=frame.width, height=frame.height, space=self.space, elements=table if table else None)
        queue: asyncio.Queue = asyncio.Queue()
        n_cmds = 0
        watchers: list[asyncio.Task] = []

        async def dispatcher() -> None:
            while True:
                item = await queue.get()
                if item is None:
                    return
                cmd, timing, assessment = item
                if self._hold is not None:
                    await self._hold.wait()  # an overlapped step_done may still end the task
                if self._clarification_asked or self._clarification_no:
                    if assessment is not None:
                        assessment.cancel()
                    continue
                await self._dispatch(cmd, timing, frame, assessment)
                if self.killswitch.stopped:
                    continue  # the lines left in the queue are skipped as interrupted
                if (
                    cmd.verb in MUTATING
                    and timing.extra.get("verdict") != "deny"
                    and timing.dispatched_t is not None
                ):
                    self._turn_mutated = True
                if not self.cfg.dry_run and cmd.verb in MUTATING and timing.dispatched_t is not None:
                    w = asyncio.create_task(self._watch_app_response(timing))
                    watchers.append(w)
                    self._watchers.append(w)

        assessments = []
        disp_task = asyncio.create_task(dispatcher())
        replan_task = None
        replan = self.cfg.replan_check if self.cfg.replan_check is not None else not self.cfg.dry_run
        if replan and not self.cfg.guide:
            replan_task = asyncio.create_task(self._replan_watch(request_t))
        stream = self._plan_stream(messages, images, frame)
        line_start: float | None = None
        stopped = False
        text_parts: list[str] = []

        done_queued = False
        end_of_step = False

        def handle(parsed: list, now: float, ls: float | None) -> None:
            nonlocal n_cmds, done_queued, end_of_step
            pt = getattr(self.provider, "timing", None)
            headers_t = _mono_to_session(self.clock, getattr(pt, "headers_at", None))
            for p in parsed:
                if end_of_step and getattr(p, "verb", None) != "release":
                    continue
                if done_queued:
                    # `done` ends the turn: lines the model wrote after it never run.
                    self.print(f"ignored after done: {p.raw}")
                    self._log("after_done", turn=turn, raw=p.raw)
                    continue
                if isinstance(p, Rejected):
                    self.print(f"rejected: {p.raw!r} ({p.reason})")
                    self.feedback.append(
                        f"rejected {p.raw!r}: {p.reason}. Skipped the rest of the turn except releases."
                    )
                    self._log("rejected", raw=p.raw, reason=p.reason)
                    self._turn_rejected = True
                    continue
                # A failed click or focus would send later typing to the old
                # field. Keep explicit releases for input already held.
                if self._turn_rejected and p.verb != "release":
                    done_queued = p.verb == "done"
                    continue
                n_cmds += 1
                t = ActionTiming(
                    turn=turn,
                    index=n_cmds,
                    command=p.raw,
                    frame_t=obs_t,
                    request_t=request_t,
                    headers_t=headers_t,
                    line_start_t=ls if ls is not None else now,
                    line_done_t=now,
                )
                self.print(f"cmd {turn}.{n_cmds}  {p.raw}")
                context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
                assessment = asyncio.create_task(self.gate.assess(p, frame, context, **self._plan(p)))
                assessments.append(assessment)
                queue.put_nowait((p, t, assessment))
                if self.cfg.review_actions and p.verb in (MUTATING | {"point", "inspect", "say"}) - {"hold"}:
                    end_of_step = True
                if p.verb == "open" and self.cfg.app_client and not self.cfg.background and not self.cfg.dry_run:
                    end_of_step = True
                if p.verb == "done":
                    done_queued = True

        try:
            async for chunk in stream:
                now = self.clock.now()
                text_parts.append(chunk)
                if self.killswitch.stopped or self.interrupted.is_set():
                    stopped = True
                    break
                if line_start is None and chunk.strip():
                    line_start = now
                if "\n" in chunk:
                    parsed = parser.feed(chunk)
                    handle(parsed, now, line_start)
                    line_start = now if parser.buffer.strip() else None
                else:
                    parser.feed(chunk)
            else:
                handle(parser.flush(), self.clock.now(), line_start)
            queue.put_nowait(None)
            await disp_task
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(exc, Exception):
                self.print(f"provider error: {type(exc).__name__}: {str(exc)[:300]}")
                self._log("provider_error", error=str(exc)[:500])
            children = [disp_task, *assessments, *watchers]
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            stopped = True  # close the model stream below
            raise
        finally:
            if replan_task:
                replan_task.cancel()
            aclose = getattr(stream, "aclose", None)
            if stopped and aclose:
                try:
                    await aclose()
                except Exception:
                    pass
        pt = getattr(self.provider, "timing", None)
        ttft = None
        if pt is not None and pt.first_token_at is not None:
            ttft = (pt.first_token_at - pt.request_start) * 1000
        self._log(
            "turn_done",
            turn=turn,
            commands=n_cmds,
            text="".join(text_parts),
            prose=parser.prose[-5:],
            ttft_ms=ttft,
            input_tokens=getattr(pt, "input_tokens", None),
            output_tokens=getattr(pt, "output_tokens", None),
        )
        if n_cmds == 0:
            self.feedback.append("Your last reply had no valid command lines. Reply with commands only.")
            if parser.prose:
                self.print(f"model prose (ignored): {parser.prose[-1][:160]!r}")
        # App-response watchers keep running into the next turn: they only
        # fill in clocks, and the loop waits for the screen to react itself.
        # The dispatcher may have stopped after the provider's last chunk.
        return n_cmds, stopped or self.killswitch.stopped

    def _asked(self) -> bool:
        """This turn said something and did nothing else: no action, no wait,
        no pointing or inspecting, no done."""
        return "say" in self._turn_verbs and self._turn_verbs <= {"say", "note", "task"}

    def _repeats(self, cmd: Command) -> bool:
        """Record an action line; True when it should not run: the last two
        turns ran these same actions and this turn is starting a third copy."""
        i = len(self._turn_actions)
        self._turn_actions.append(cmd.as_written)
        return self._repeat_streak >= 1 and self._turn_actions == self._prev_actions[: i + 1]

    def _after_repeat(self, changes0: int | None, result: RunResult) -> bool:
        """After a turn: update the repeat streak, warn on the first repeat.
        True when the turn only tried to repeat itself again (every action
        was skipped): the run is stuck. A repeat counts only when the screen
        did not change during the turn: the same click on a wizard's Next, or
        the same scroll down a page, that keeps changing the screen is making
        progress, not stuck."""
        acts = self._turn_actions
        if not acts:
            return False  # a turn without actions (say, wait) neither repeats nor resets
        # Counted, not timed: a changed frame pushed during the turn can carry
        # the same clock reading as the turn's start where the clock is coarse.
        moved = changes0 is not None and getattr(self.ring, "changes", changes0) > changes0
        if acts == self._prev_actions and not moved:
            self._repeat_streak += 1
        else:
            self._repeat_streak = 0
        self._prev_actions = list(acts)
        if len(self._repeat_blocked) == len(acts):
            result.status = "stuck"
            result.error = ("skipped a third attempt at the same actions: " + "; ".join(self._repeat_blocked))[:300]
            return True
        if self._repeat_streak == 1:
            self.feedback.append(
                "You wrote exactly the same actions as last turn: " + "; ".join(acts) + ". They did not finish "
                "the task. Do something different, or say what is blocking you. The same actions again will be "
                "skipped."
            )
        return False

    async def _replan_watch(self, request_t: float) -> None:
        """Mid-stream stale-plan detection: an unexpected screen change (not
        right after our own action) triggers a `needs_replan` question."""
        checked_seq = 0
        base = self.ring.newest()  # what the planner was shown
        while True:
            await asyncio.sleep(0.1)
            f = self.ring.newest()
            if f is None or not f.changed or f.t <= request_t or f.seq <= checked_seq:
                continue
            if self._last_dispatch_t is not None and f.t - self._last_dispatch_t < 1.0:
                continue
            checked_seq = f.seq
            if self._small_change(f, base):
                continue  # a caret, a counter, the pointer: not a stale plan
            plan = "; ".join(self.confirmed[-6:]) or self.task
            answers = await self._decide(
                [dq.needs_replan()], text=f"Task: {self.task}\nPlan so far: {plan}", images=[f]
            )
            if answers and (answers[0].probability or 0) >= 0.6:
                self.print(f"needs_replan p={answers[0].probability:.2f}: stopping this turn")
                self.feedback.append("The screen changed unexpectedly; re-plan from the new screenshot.")
                self.interrupt("needs_replan")
                return

    def _small_change(self, f: Frame, base: Frame | None = None) -> bool:
        """True when the client says only a small region changed ([] = none).

        Never small when, compared with `base`, a window appeared or closed
        (the client's window count) or the captured area changed size: a
        dialog or sheet matters however few pixels it covers."""
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        rect = f.meta.get("changed_rect")
        if not isinstance(rect, list):
            return False
        if not rect:
            return True
        if len(rect) != 4:
            return False
        return rect[2] * rect[3] < self.cfg.replan_min_area * f.width * f.height

    async def _settle(self) -> None:
        """Wait (bounded) until the screen shows a reaction to our last action."""
        if not self.cfg.dry_run and self._last_dispatch_t is not None:
            await self.ring.wait_change_after(self._last_dispatch_t, self.cfg.app_response_timeout_s)

    async def _app_state(self, frame: Frame) -> str:
        """Element names and values for a step_done question, so a decider
        can read the result label instead of only squinting at pixels."""
        if self.elements is None:
            return ""
        # Never wait here (a decision is on the critical path) and never use a
        # table read before this frame: its values could contradict the image.
        table = self.elements.for_frame(frame.width, frame.height)
        state = table.state_text() if table and table.frame_seq >= frame.seq else ""
        return f"\nApp state from accessibility (untrusted app text): {state}" if state else ""

    def frontmost_app(self) -> str | None:
        """The frontmost app's name, when the client reports it (None: unknown)."""
        return None

    def notes_app(self) -> str | None:
        """The app whose notes this turn may see (None: no notes)."""
        return self.frontmost_app()

    def _app_check(self) -> str | None:
        """After `open "X"`: why the screen does not show X in front, or None.
        Unknown (no report, dry run) is None: step_done still judges the frame.
        Only where `open` activates the app (Drive). Background opens it
        without bringing it forward, so another app in front is normal there."""
        if self._opened is None or self.cfg.dry_run or self.cfg.background:
            return None
        front = self.frontmost_app()
        if not front or same_app(self._opened, front):
            return None
        return f'"{self._opened}" is not in front (the frontmost app is "{front}")'

    async def _early_done(self) -> float | None:
        """step_done about the whole task on the settled frame."""
        frame = self.ring.newest()
        if frame is None:
            return None
        if self._app_check():
            return 0.0
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: everything the task asks for is complete."
            + await self._app_state(frame),
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        self.print(f"early step_done p={answers[0].probability:.2f} ({answers[0].latency_ms:.0f} ms)")
        return answers[0].probability

    async def _verify_done(self, summary: str) -> float | None:
        await self._settle()  # the done turn may have acted: judge the frame that shows it
        if why := self._app_check():
            self.print(f"done refused: {why}")
            self._log("done_check", ok=False, reason=why)
            self.feedback.append(f"You wrote done, but {why}. Check the screen and continue, or say what went wrong.")
            return 0.0
        frame = self.ring.newest()
        if frame is None:
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: {summary}" + await self._app_state(frame),
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        p = answers[0].probability
        self.print(f"step_done p={p:.2f} ({answers[0].backend}, {answers[0].latency_ms:.0f} ms)")
        return p

    # -------------------------------------------------------------------- run
    async def run(self, task: str) -> RunResult:
        """Run a task. Held keys and buttons are released however it ends,
        including a cancel (user stop, session closed) or an unexpected error."""
        try:
            return await self._run(task)
        except BaseException:
            for w in self._watchers:
                w.cancel()
            self._watchers = []
            await self._let_go_bounded("run ended with an error or a cancel")
            released = self.executor.release_all()
            if released:
                self.print(f"released held input: {' '.join(e.describe() for e in released)}")
            raise

    async def _run(self, task: str) -> RunResult:
        self.task = task
        start = self.clock.now()
        if self.tasks.active() is None:
            self.tasks.add(task, activate=True)
        first = self.ring.newest() or await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult("error", error="no frames captured (Screen Recording permission?)")
        if self.transcript:
            await self.ground_target(self.transcript[-1], first)
        else:
            await self.ground_target(task, first)
        result = RunResult("max_turns")
        turn = 0
        replans = idle = 0
        while turn - replans < self.cfg.max_turns:
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self.clock.now() - start > self.cfg.max_seconds:
                result.status = "timeout"
                break
            if self.interrupted.is_set():
                await self._let_go_before_exit("interrupted")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                self.print("interrupted: waiting for the user to be idle for 1.5 s")
                while self.user_idle and self.user_idle() < 1.5 and not self.killswitch.stopped:
                    await asyncio.sleep(0.1)
                self.interrupted.clear()
                self.feedback.append("The user interrupted; re-check the screen before acting.")
            turn += 1
            early = None
            if (
                self._turn_mutated
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and not self.cfg.dry_run
            ):
                # Overlap: the planner starts on the same frame while step_done
                # judges it; the planner's commands wait for the answer.
                self._hold = asyncio.Event()
                early = asyncio.create_task(self._early_done())
            self._turn_mutated = False
            self._inspected = self._showed = self._refused_turn = False
            self._turn_rejected = False
            self._turn_verbs = set()
            self._turn_actions, self._repeat_blocked = [], []
            self._stale_plan = False
            self._progress = False
            changes0 = getattr(self.ring, "changes", None)
            self._replans = replans
            turn_task = asyncio.create_task(self._turn(turn))
            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                if p is not None and p != 0.5 and p >= self.cfg.early_done_threshold:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    self._hold = None
                    self._log("early_done", turn=turn, p=p)
                    result.status, result.verified_p = "done", p
                    result.summary = f"verified complete by step_done (p={p:.2f}) without another planner turn"
                    turn -= 1  # that planner turn was abandoned before it acted
                    break
                self._hold.set()
                self._hold = None
            try:
                n, stopped = await turn_task
            except Exception as exc:
                result.status, result.error = "error", f"{type(exc).__name__}: {str(exc)[:300]}"
                break
            result.commands += n
            if self.killswitch.stopped:  # also when a line stopped it after the stream ended
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self.cfg.review_actions and self._stale_plan and not self._progress:
                if replans >= self.cfg.max_replans:
                    result.status, result.error = "stuck", "Layout kept changing. Replan limit reached."
                    break
                replans += 1
                await self._settle()
                continue
            if self.cfg.review_actions or self.cfg.background:
                # Repeated refused shortcuts must not leave input held for the
                # entire task budget. A successful background turn resets it.
                progress = self._progress if self.cfg.review_actions else not self._refused_turn
                idle = 0 if progress else idle + 1
                if (idle >= self.cfg.max_idle_turns and not self._done_summary
                        and not self._asked() and not self.pending_clarification):
                    result.status, result.error = "stuck", f"No verified progress for {idle} turns."
                    break
            if self._clarification_no:
                # The user rejected the candidate target: replan on the next turn.
                self._clarification_no = False
                continue
            if self.pending_clarification is not None and self._clarification_asked:
                result.status = "asked"
                result.summary = self.pending_clarification.question
                self._log("asked", turn=turn, said=result.summary, confidence=self.pending_clarification.confidence)
                break
            if self._turn_rejected:
                # A valid prefix is no proof of completion. Still let the
                # screen settle and check for repeated actions below.
                self._turn_mutated = False
            elif self.cfg.guide and self._showed and (self._done_summary is not None or not self._inspected):
                # Answered (or nothing more to look at): the user acts next.
                # Nothing changed on screen, so there is nothing to verify.
                # A turn whose lines were all refused gets another turn, with
                # the refusals as feedback.
                result.status = "done"
                result.summary = self._done_summary or " ".join(self.said[-2:]) or "answered"
                break
            elif self._done_summary is None and self._asked():
                # The model needs the user (the prompt says: use say). Another
                # turn would only ask again on the same screen; the user
                # answers with a new request.
                result.status, result.summary = "asked", self.said[-1]
                self._log("asked", turn=turn, said=self.said[-1])
                break
            elif self._done_summary is not None:
                summary = self._done_summary
                p = await self._verify_done(summary) if self.cfg.verify_done else None
                result.verified_p = p
                if self.cfg.verify_done and not self.cfg.dry_run and (p is None or p == 0.5):
                    # The action may have succeeded. Don't repeat it just because the decider can't tell.
                    result.status, result.summary = "unverified", summary
                    reason = "returned no verdict" if p is None else "was inconclusive (p=0.5)"
                    result.error = f"model said done but step_done {reason}"
                    break
                if p is not None and p < self.cfg.done_threshold:
                    # Verification already waited for the screen. Count this
                    # attempt before a retry, including a skipped last turn.
                    if not self.cfg.dry_run and self._after_repeat(changes0, result):
                        break
                    if not self.cfg.dry_run and turn - replans < self.cfg.max_turns:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    why = "dry-run: the screen never changes" if self.cfg.dry_run else "no turns left"
                    result.status = "unverified"
                    result.summary = summary
                    result.error = (
                        f"model said done but step_done p={p:.2f} < {self.cfg.done_threshold} "
                        f"(the latest screenshot does not show the claimed effect; {why})"
                    )
                    break
                result.status, result.summary = "done", summary
                break
            # Let the screen react before the next observation.
            await self._settle()
            if self._after_repeat(changes0, result):
                break
        result.turns = turn
        # Clocks still waiting for a screen change are not worth waiting for.
        for w in self._watchers:
            w.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        self._watchers = []
        await self._let_go_before_exit(f"run ended: {result.status}")
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        result.timings = self.timings
        for t in self.timings:
            self._log("timing", **t.to_dict())
        self._log(
            "run_done",
            status=result.status,
            summary=result.summary,
            turns=turn,
            commands=result.commands,
            error=result.error,
        )
        return result


def timing_table(timings: list[ActionTiming]) -> str:
    cols = ["observation", "transport", "inference", "line", "dispatch", "app_response", "feedback", "total"]
    short = ["obs", "net", "inf", "line", "disp", "app", "fb", "total"]
    head = f"{'#':>5}  {'command':<34}" + "".join(f"{s:>7}" for s in short)
    rows = [head, "-" * len(head)]
    for t in timings:
        c = t.clocks()
        cells = "".join(f"{'-' if c[k] is None else f'{c[k]:.0f}':>7}" for k in cols)
        cmd = t.command if len(t.command) <= 34 else t.command[:31] + "..."
        rows.append(f"{t.turn}.{t.index:<3}  {cmd:<34}{cells}")
    return "\n".join(rows)
