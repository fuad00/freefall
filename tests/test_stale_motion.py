"""The stale-target check on screens that never sit still.

Drive, Slay the Spire 2 (an animated menu and combat screen): the model takes
2-4 s to think and stream a click, so the check ran on every line. It compared
the 17 x 17 px around the target byte for byte, and an animated background or
an idle character never repeats its pixels, so every click was refused as
`stale_target`, re-planned on a fresher frame (which had moved again), and the
run ended at max_turns without a single click. The same happens next to a
playing video, a live chart, a spinner, or anything else that keeps moving.

A change now counts only above a noise floor, and a target that was already
moving in the frames up to the turn's own is not stale for moving on: the
model saw a moving target, and no later frame can show it still. A screen
that was still and then changed (a dialog opened, the page navigated) is
stale as before.
"""

from io import BytesIO

from PIL import Image, ImageDraw

from freefall.commands import parse_line
from freefall.server.dispatch import MOTION_WINDOW_S, changed_near, stale
from freefall.types import Frame

W, H = 400, 300


def jpeg(color="white", square=None, shade=0) -> bytes:
    """A frame of `color` with an optional grey square (x, y, size) of `shade`."""
    im = Image.new("RGB", (W, H), color)
    if square:
        x, y, n = square
        ImageDraw.Draw(im).rectangle((x, y, x + n, y + n), fill=(shade, shade, shade))
    buf = BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def frame(t, seq, **kw) -> Frame:
    return Frame(jpeg(**kw), W, H, t, seq=seq)


CLICK = parse_line("click 100 100")


def test_jpeg_noise_and_small_changes_are_not_stale():
    old = frame(1.0, 1)
    # Re-encoded at another quality: the bytes differ, the picture does not.
    buf = BytesIO()
    Image.new("RGB", (W, H), "white").save(buf, "JPEG", quality=60)
    noisy = Frame(buf.getvalue(), W, H, 4.0, seq=2)
    assert old.jpeg != noisy.jpeg
    assert not stale(CLICK, old, noisy, 4.5)
    # A faint change in the corner of the box (a fading shadow).
    faint = frame(4.0, 2, square=(106, 106, 2), shade=200)
    assert not changed_near(old, faint, (92, 92, 109, 109))
    assert not stale(CLICK, old, faint, 4.5)


def test_a_blinking_caret_is_not_stale_but_a_changed_label_is():
    def drawn(shapes):
        im = Image.new("RGB", (W, H), "white")
        for box in shapes:
            ImageDraw.Draw(im).rectangle(box, fill="black")
        buf = BytesIO()
        im.save(buf, "JPEG", quality=80)
        return Frame(buf.getvalue(), W, H, 4.0, seq=2)

    old = frame(1.0, 1)
    caret = drawn([(100, 94, 100, 106)])  # 1 px wide, 13 px tall
    assert not stale(CLICK, old, caret, 4.5)
    label = drawn([(94, 97, 106, 99), (94, 102, 106, 104)])  # two short strokes of text
    assert stale(CLICK, old, label, 4.5)


def test_a_still_screen_that_changed_is_stale():
    old = frame(1.0, 1)
    dialog = frame(3.0, 2, square=(60, 60, 80), shade=40)  # a dialog over the target
    earlier = [frame(0.2, 0), frame(0.6, 0)]  # still before the turn's frame
    assert stale(CLICK, old, dialog, 3.5, earlier)
    assert stale(CLICK, old, dialog, 3.5)  # no history: the change alone decides


def test_a_target_that_was_already_moving_is_not_stale():
    # An animation over the target: it alternates in every frame.
    def anim(t, seq, on):
        return frame(t, seq, square=(90, 90, 20), shade=0 if on else 160)

    earlier = [anim(0.4, 1, True), anim(0.8, 2, False)]
    turn = anim(1.2, 3, True)
    latest = anim(4.0, 9, False)
    assert stale(CLICK, turn, latest, 4.5)  # without the history it looks like a new screen
    assert not stale(CLICK, turn, latest, 4.5, earlier)


def test_motion_needs_two_recent_changes_before_the_turn():
    def anim(t, seq, on):
        return frame(t, seq, square=(90, 90, 20), shade=0 if on else 160)

    turn = anim(5.0, 3, True)
    latest = anim(8.0, 9, False)
    # One change only (a page that was loading): not motion.
    one = [anim(4.0, 1, True), anim(4.5, 2, False)][1:]
    assert stale(CLICK, turn, latest, 8.5, one)
    # Two changes, but the first pair is older than the motion window.
    old = [anim(5.0 - MOTION_WINDOW_S - 1, 1, True), anim(4.5, 2, False)]
    assert stale(CLICK, turn, latest, 8.5, old)
    # Motion elsewhere on the screen does not excuse a change at the target.
    elsewhere = [
        frame(4.0, 1, square=(300, 200, 20), shade=0),
        frame(4.5, 2, square=(300, 200, 20), shade=160),
    ]
    still_turn = frame(5.0, 3, square=(300, 200, 20), shade=0)
    dialog = frame(8.0, 9, square=(60, 60, 80), shade=40)
    assert stale(CLICK, still_turn, dialog, 8.5, elsewhere)


def test_young_frames_and_resized_screens_keep_their_rules():
    old = frame(1.0, 1)
    changed = frame(2.0, 2, square=(60, 60, 80), shade=40)
    assert not stale(CLICK, old, changed, 1.0 + 1.5)  # within STALE_AFTER_S
    resized = Frame(jpeg(), W + 10, H, 4.0, seq=3)
    assert stale(CLICK, old, resized, 4.5, [frame(0.2, 0, square=(90, 90, 20)), frame(0.6, 0)])


def test_a_drag_is_stale_when_either_end_changed():
    drag = parse_line("drag 20 20 380 280")
    old = frame(1.0, 1)
    end_changed = frame(4.0, 2, square=(360, 260, 30), shade=40)  # a dialog at the drop point only
    assert stale(drag, old, end_changed, 4.5)
    middle_changed = frame(4.0, 2, square=(150, 100, 100), shade=40)  # between the ends
    assert not stale(drag, old, middle_changed, 4.5)
