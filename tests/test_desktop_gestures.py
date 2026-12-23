"""Regression tests for the remote-desktop touch gestures.

A one-finger swipe used to be replayed as mouse-down / move / mouse-up, which
selected text or dragged windows instead of scrolling. These tests pin down
the fixed behaviour:

* swipes travel through the wheel pipeline and never press a mouse button,
* pixel deltas survive as real wheel notches (with a carried remainder),
* pinch zoom is handled in the viewer, and the desktop zoom path still works,
* the viewer itself is served from ``desktop_client.html`` without caching.
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / ".github"))

spec = importlib.util.spec_from_file_location("telegram_runner", REPO / ".github" / "runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def _stub(name, **attrs):
    """Install a tiny stand-in for an optional screen-capture dependency."""
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules.setdefault(name, module)


def _install_capture_stubs():
    """cv2/mss are not needed to exercise the routes or the gesture maths."""
    cv2 = types.ModuleType("cv2")
    cv2.COLOR_BGRA2BGR = 0
    cv2.COLOR_BGR2GRAY = 6
    cv2.INTER_AREA = 3
    cv2.IMWRITE_JPEG_QUALITY = 1
    cv2.IMWRITE_WEBP_QUALITY = 2
    cv2.IMWRITE_PNG_COMPRESSION = 3
    cv2.cvtColor = lambda frame, code: frame
    cv2.resize = lambda frame, size, interpolation=None: frame
    cv2.imencode = lambda ext, frame, params: (
        True, mock.Mock(tobytes=lambda: "jpeg-{}".format(ext).encode()))
    sys.modules["cv2"] = cv2

    class _Sct:
        monitors = [{}, {"width": 1920, "height": 1080}]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def grab(self, monitor):
            try:
                import numpy
                return numpy.zeros((1080, 1920, 4), dtype=numpy.uint8)
            except ImportError:                     # pragma: no cover
                return _Frame()

    mss = types.ModuleType("mss")
    mss.mss = lambda: _Sct()
    sys.modules["mss"] = mss


class _Frame:
    """Minimal numpy-like BGRA frame."""

    shape = (1080, 1920, 4)


class FakePyAutoGUI:
    """Records what the server asks the mouse and keyboard to do."""

    def __init__(self):
        self.calls = []

    def scroll(self, amount):
        self.calls.append(("scroll", amount))

    def hscroll(self, amount):
        self.calls.append(("hscroll", amount))

    def click(self, x=None, y=None):
        self.calls.append(("click", x, y))

    def rightClick(self, x=None, y=None):
        self.calls.append(("rightclick", x, y))

    def doubleClick(self, x=None, y=None):
        self.calls.append(("doubleclick", x, y))

    def moveTo(self, x, y, duration=0):
        self.calls.append(("moveTo", x, y))

    def dragTo(self, x, y, duration=0, button=None):
        self.calls.append(("dragTo", x, y))

    def hotkey(self, *keys):
        self.calls.append(("hotkey",) + keys)

    def position(self):
        return types.SimpleNamespace(x=100, y=200)

    def press(self, key):
        self.calls.append(("press", key))

    def write(self, text, interval=0):
        self.calls.append(("write", text))

    def mouse_button_names(self):
        return [c for c in self.calls if c[0] in ("click", "rightclick", "doubleclick", "dragTo")]


class ViewerPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = runner._desktop_client_html()

    def test_viewer_is_served_from_its_own_file(self):
        self.assertIn("<!DOCTYPE html>", self.page)
        self.assertIn("pointerdown", self.page)
        self.assertIn("GitHub VM Remote Desktop", self.page)

    def test_one_finger_swipe_scrolls_instead_of_dragging(self):
        # The old viewer mapped touchend to a mouse drag; that is the bug.
        self.assertNotIn("action:'drag', x_ratio:startX", self.page)
        self.assertNotIn("postInput({action:'drag', x_ratio:startX", self.page)
        # ... and the new one sends scroll pixels from a pointer swipe.
        self.assertIn("queueScroll", self.page)
        self.assertIn("single.mode = (swipeMode === 'pan') ? 'pan' : 'scroll'", self.page)

    def test_pointer_is_parked_once_per_gesture_not_per_scroll_step(self):
        # Regression: the pointer used to be moved on every scroll request,
        # so it visibly ran up and down the screen during a swipe.
        self.assertIn("function parkPointer(ratio)", self.page)
        self.assertIn("parkPointer(ratioAt(e.clientX, e.clientY))", self.page)
        # The wheel request must not carry a position (which the server used
        # to move the pointer to).
        self.assertNotIn("x_ratio: scrollQueue.x", self.page)
        self.assertIn("{action: 'scroll', pixels: true, dx: dx, dy: dy, reset: reset}",
                      self.page)

    def test_swipe_distance_is_desktop_pixels_not_picture_pixels(self):
        # The picture is 960 px for a 1920 px desktop, so a finger pixel is
        # two desktop pixels; without this the page scrolled half as far.
        self.assertIn("var unit = screenW / Math.max(1, frameW);", self.page)
        self.assertIn("var desktop = screenW / Math.max(1, frameW);", self.page)

    def test_fit_uses_the_picture_size(self):
        # Fitting against the desktop size left a fitted phone view at half
        # size ("fails to fit the screen") and doubled the swipe distance.
        source = self.page[self.page.index("function computeFit()"):
                            self.page.index("function maxZoom()")]
        self.assertIn("frameW", source)
        self.assertNotIn("screenW", source)

    def test_pinch_zoom_is_implemented_client_side(self):
        self.assertIn("startPinch", self.page)
        self.assertIn("zoomTo(zoom * ratio", self.page)
        self.assertIn("minZoom()", self.page)
        self.assertIn("zoomIn", self.page)

    def test_browser_page_zoom_and_pull_to_refresh_are_blocked(self):
        self.assertIn("touch-action:none", self.page)
        self.assertIn("gesturestart", self.page)
        self.assertIn("overscroll-behavior:none", self.page)

    def test_tiles_are_drawn_in_payload_order(self):
        # Parallel tile fetches must not be able to draw out of order:
        # batches are delivered strictly in arrival order and a full
        # frame invalidates older generations.
        self.assertIn("tileBatches", self.page)
        self.assertIn("nextDrawBatch", self.page)
        self.assertIn("invalidateTiles", self.page)
        self.assertIn("drawReadyBatches", self.page)

    def test_long_press_and_tap_are_distinguished(self):
        self.assertIn("LONG_PRESS_MS", self.page)
        self.assertIn("action: 'rclick'", self.page)
        self.assertIn("action: 'click'", self.page)


class ScrollFlingerTests(unittest.TestCase):
    def setUp(self):
        self.flinger = runner._ScrollFlinger()

    def _notches(self, steps):
        return [n for step in steps for n in step]

    def test_swipe_pixels_become_wheel_notches(self):
        steps = self.flinger.feed(0, -300, reset=True)
        total = sum(ny for _, ny in steps)
        self.assertLess(total, 0, "swiping up must scroll the page up (down the content)")
        self.assertGreaterEqual(abs(total), 2)

    def test_slow_swipe_is_not_lost_to_rounding(self):
        total = 0
        for _ in range(30):                     # 30 x 10 px == one 300 px swipe
            for _, ny in self.flinger.feed(0, -10):
                total += ny
        self.assertLessEqual(total, -2, "smooth slow swipe should still scroll")

    def test_remainder_is_kept_between_moves(self):
        self.assertEqual(self.flinger.feed(0, -50), [])
        self.assertEqual(self.flinger.feed(0, -50), [(0, -1)])

    def test_reset_starts_a_clean_gesture(self):
        self.flinger.feed(0, -60)
        self.assertEqual(self.flinger.feed(0, -10, reset=True), [])
        # only the remainder of this gesture is carried over
        self.assertLess(self.flinger.carry_y, 0)
        self.assertGreater(self.flinger.carry_y, -0.3)

    def test_flick_is_capped_so_it_does_not_keep_scrolling(self):
        steps = self.flinger.feed(0, -50000, reset=True)
        self.assertLessEqual(max(abs(ny) for _, ny in steps), runner.WHEEL_MAX_NOTCHES)
        self.assertLess(abs(self.flinger.carry_y), 1.0)
        self.assertEqual(self.flinger.feed(0, 0), [])

    def test_diagonal_swipe_sends_both_directions(self):
        steps = self.flinger.feed(-200, 100, reset=True)
        self.assertIn((-2, 0), steps)
        self.assertIn((0, 1), steps)

    def test_bad_values_are_ignored(self):
        self.assertEqual(self.flinger.feed("nope", None), [])
        self.assertEqual(self.flinger.feed(float("nan"), 0), [])

    def test_queue_is_ordered_for_the_worker(self):
        self.flinger.feed(0, -300, reset=True)
        queued = self.flinger.take()
        self.assertTrue(queued)
        self.assertEqual(self.flinger.take(), [])


class ScaleTests(unittest.TestCase):
    def test_scale_is_clamped(self):
        self.assertEqual(runner._safe_scale(2), 2.0)
        self.assertEqual(runner._safe_scale(0), 1.0)
        self.assertEqual(runner._safe_scale(-5), 1.0)
        self.assertEqual(runner._safe_scale("abc"), 1.0)
        self.assertEqual(runner._safe_scale(None), 1.0)
        self.assertLessEqual(runner._safe_scale(99), 4.0)
        self.assertGreaterEqual(runner._safe_scale(0.01), 0.25)


class InputRouteTests(unittest.TestCase):
    """Exercise /input and / through Flask's test client."""

    @classmethod
    def setUpClass(cls):
        _install_capture_stubs()
        try:
            cls.app = runner.create_desktop_app()
        except ImportError as exc:          # flask not installed
            raise unittest.SkipTest(f"flask unavailable: {exc}")

    def setUp(self):
        self.gui = FakePyAutoGUI()
        patch = mock.patch.object(runner, "_ensure_pyautogui", return_value=self.gui)
        patch.start()
        self.addCleanup(patch.stop)
        runner._scroll_flinger.reset()
        self.client = self.app.test_client()

    def post(self, payload):
        return self.client.post("/input", json=payload)

    def test_index_page_is_not_cached(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        self.assertIn(b"pointerdown", response.data)

    def test_swipe_scrolls_with_the_wheel_and_never_Presses_a_button(self):
        response = self.post({"action": "scroll", "pixels": True,
                              "dx": 0, "dy": -250, "reset": True})
        self.assertTrue(response.get_json()["ok"])
        # let the single wheel worker drain the queue
        for _ in range(50):
            if not runner._scroll_flinger.pending and self.gui.calls:
                break
            import time
            time.sleep(0.02)
        scrolls = [c for c in self.gui.calls if c[0] in ("scroll", "hscroll")]
        self.assertTrue(scrolls, "a swipe must produce wheel events")
        self.assertLess(min(c[1] for c in scrolls), 0)
        self.assertEqual(self.gui.mouse_button_names(), [],
                         "scrolling must not press a mouse button")

    def test_swipe_wheel_values_are_scaled_to_wheel_delta_units(self):
        # PyAutoGUI forwards its argument untouched to mouse_event()'s dwData,
        # and Windows only turns the wheel for multiples of WHEEL_DELTA (120).
        # Sending the bare notch count (the flinger caps at 8) is a fraction of
        # a notch, so Windows dropped every swipe without raising an error and
        # scrolling looked dead while every request still answered {"ok":true}.
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            self.post({"action": "scroll", "pixels": True, "dx": 0, "dy": -300,
                       "reset": True})
            self._drain()
            scrolls = [value for name, value in self.gui.calls if name == "scroll"]
        self.assertTrue(scrolls, "a swipe must still produce wheel events")
        self.assertLess(min(scrolls), 0, "the sign must survive the scaling")
        self.assertTrue(all(value % 120 == 0 for value in scrolls),
                        "wheel values must be whole WHEEL_DELTA steps: %r" % (scrolls,))

    def test_wheel_units_helper_scales_and_tolerates_garbage(self):
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            self.assertEqual(runner._wheel_units(3), 360)
            self.assertEqual(runner._wheel_units(-3), -360)
            self.assertEqual(runner._wheel_units(0), 0)
            self.assertEqual(runner._wheel_units(None), 0)
            self.assertEqual(runner._wheel_units("nonsense"), 0)

    def test_horizontal_swipe_uses_hscroll_when_available(self):
        self.post({"action": "scroll", "pixels": True, "dx": -400, "dy": 0, "reset": True})
        import time
        for _ in range(50):
            if any(c[0] == "hscroll" for c in self.gui.calls):
                break
            time.sleep(0.02)
        self.assertTrue([c for c in self.gui.calls if c[0] == "hscroll"])

    def _drain(self):
        import time
        for _ in range(50):
            if not runner._scroll_flinger.pending and self.gui.calls:
                break
            time.sleep(0.02)
        time.sleep(0.15)

    def test_swipe_parking_the_pointer_moves_it_once(self):
        # A wheel notch goes to the window under the pointer, so the viewer
        # parks it under the finger when the touch starts (action "pointer").
        response = self.post({"action": "pointer", "x_ratio": 0.25, "y_ratio": 0.75})
        self.assertEqual(response.get_json()["at"], [480, 810])
        self.assertEqual([c for c in self.gui.calls if c[0] == "moveTo"],
                         [("moveTo", 480, 810)])

    def test_swipe_never_drags_the_pointer_along(self):
        # The old build moved the pointer on *every* scroll request, which is
        # why the pointer was seen racing up and down the screen while
        # swiping. Scroll requests now move nothing, even if they carry a
        # position (older viewers did).
        for dy in (-100, -100, -100, -100):
            self.post({"action": "scroll", "pixels": True, "dx": 0, "dy": dy,
                       "x_ratio": 0.1, "y_ratio": 0.1})
        self._drain()
        self.assertEqual([c for c in self.gui.calls if c[0] == "moveTo"], [])
        self.assertTrue([c for c in self.gui.calls if c[0] == "scroll"])
        self.assertEqual(self.gui.mouse_button_names(), [])

    def test_scroll_reports_nothing_to_move_and_keeps_the_wheel_running(self):
        body = self.post({"action": "scroll", "pixels": True, "dx": 0, "dy": -260,
                          "reset": True}).get_json()
        self.assertTrue(body["ok"])
        self.assertNotIn("at", body)
        self._drain()
        self.assertTrue([c for c in self.gui.calls if c[0] == "scroll"])

    def test_legacy_notch_scroll_still_works(self):
        # Legacy {"amount": N} callers sent wheel *units* (300 = 2.5
        # notches). On Windows that must reach pyautogui as whole
        # WHEEL_DELTA steps (rounded to 3 notches = -360), not the raw
        # -300 which Windows only partially honours.
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            response = self.post({"action": "scroll", "amount": -300})
            self.assertTrue(response.get_json()["ok"])
            self.assertIn(("scroll", -360), self.gui.calls)

    def test_legacy_small_amount_is_treated_as_notches(self):
        # Small legacy amounts are notch counts: `scroll up 3` used to
        # send dwData=3 to Windows, which silently dropped it (< 120).
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            response = self.post({"action": "scroll", "amount": 3})
            self.assertTrue(response.get_json()["ok"])
            self.assertIn(("scroll", 360), self.gui.calls)

    def test_input_coordinates_are_clamped_to_the_screen(self):
        response = self.post({"action": "click", "x_ratio": 1.5, "y_ratio": -0.5})
        self.assertTrue(response.get_json()["ok"])
        self.assertIn(("click", 1919, 0), self.gui.calls)

    def test_input_nan_coordinates_do_not_click_outside(self):
        response = self.post({"action": "click", "x_ratio": float("nan"), "y_ratio": 0.5})
        self.assertTrue(response.get_json()["ok"])
        self.assertIn(("click", None, None), self.gui.calls)

    def test_drag_endpoints_are_clamped(self):
        self.post({"action": "drag", "x_ratio": 2.0, "y_ratio": -1.0,
                   "x2_ratio": -3.0, "y2_ratio": 1.2})
        self.assertIn(("dragTo", 0, 1079), self.gui.calls)

    def test_type_text_over_the_limit_is_rejected(self):
        too_long = "x" * (runner.MAX_INPUT_TEXT_CHARS + 1)
        response = self.post({"action": "type", "text": too_long})
        self.assertFalse(response.get_json()["ok"])
        self.assertEqual([c for c in self.gui.calls if c[0] == "write"], [])

    def test_mouse_drag_is_still_available_on_desktop(self):
        self.post({"action": "drag", "x_ratio": 0.1, "y_ratio": 0.1,
                   "x2_ratio": 0.5, "y2_ratio": 0.5})
        self.assertIn(("dragTo", 960, 540), self.gui.calls)

    def test_zoom_action_uses_ctrl_plus(self):
        response = self.post({"action": "zoom", "direction": "in"})
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertGreaterEqual(body["percent"], 100)
        hotkeys = [c for c in self.gui.calls if c[0] == "hotkey"]
        self.assertTrue(hotkeys, "desktop zoom should use the app's zoom shortcut")

    def test_stream_and_snapshot_widths_are_clamped(self):
        # The clamp runs inside the generators; check the helper the routes use.
        app_source = (REPO / ".github" / "runner.py").read_text(encoding="utf-8")
        self.assertIn('request.args.get("w")', app_source)
        self.assertIn("def _clamp_stream_width", app_source)
        self.assertIn("max(480, min(1920, width))", app_source)


class TelegramZoomCommandTests(unittest.TestCase):
    def setUp(self):
        self.send = mock.Mock()
        self.gui = FakePyAutoGUI()
        for name, value in (("send_message", self.send),
                            ("_ensure_pyautogui", mock.Mock(return_value=self.gui))):
            patch = mock.patch.object(runner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        runner._zoom_reset_state()

    def test_zoom_in_and_out_change_the_percentage(self):
        runner.do_zoom(42, "in")
        self.assertEqual(runner._zoom_percent(), 125)
        runner.do_zoom(42, "out")
        self.assertEqual(runner._zoom_percent(), 100)
        self.assertTrue(self.send.called)

    def test_zoom_reset_returns_to_100(self):
        runner.do_zoom(42, "200")
        self.assertAlmostEqual(runner._zoom_percent(), 200)
        runner.do_zoom(42, "reset")
        self.assertAlmostEqual(runner._zoom_percent(), 100)
        self.assertIn(("hotkey", "ctrl", "0"), self.gui.calls)

    def test_zoom_usage_message_for_garbage(self):
        runner.do_zoom(42, "banana")
        self.assertIn("Usage", self.send.call_args.args[1])

    def test_zoom_without_pyautogui_is_reported(self):
        with mock.patch.object(runner, "_ensure_pyautogui", return_value=None):
            runner.do_zoom(42, "in")
        self.assertIn("Could not", self.send.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
