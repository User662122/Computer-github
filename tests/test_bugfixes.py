"""Regression tests for the batch of bug fixes after the repo review.

Each test class names the bug it pins: Telegram send fallback, command
prefix collisions, legacy wheel units, clipboard quoting, process
lifecycle races, download/unzip bounds, and per-update failure isolation
in the polling loop.
"""

import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / ".github"))
spec = importlib.util.spec_from_file_location("telegram_runner_bugfixes", REPO / ".github" / "runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeProc:
    def __init__(self, out="", block=None, communicate_side_effect=None):
        self.pid = 4242
        self._out = out
        self._block = block
        self._side_effect = list(communicate_side_effect or [])
        self.stdin = None
        self.communicate_calls = 0

    def poll(self):
        return None

    def communicate(self, timeout=None):
        self.communicate_calls += 1
        if self._side_effect:
            effect = self._side_effect.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect, None
        if self._block is not None:
            self._block.wait(timeout=5)
        return self._out, None


class ParseAllowedChatIdTests(unittest.TestCase):
    def test_valid_values(self):
        self.assertIsNone(runner._parse_allowed_chat_id(None))
        self.assertIsNone(runner._parse_allowed_chat_id(""))
        self.assertEqual(runner._parse_allowed_chat_id(" 42 "), 42)
        self.assertEqual(runner._parse_allowed_chat_id("-100123"), -100123)

    def test_non_numeric_fails_with_actionable_message(self):
        with self.assertRaises(SystemExit) as caught:
            runner._parse_allowed_chat_id("@someone")
        self.assertIn("numeric Telegram chat ID", str(caught.exception))


class SendMessageTests(unittest.TestCase):
    def test_markdown_fallback_response_is_returned(self):
        bad = mock.Mock(status_code=400)
        bad.json.side_effect = ValueError("not json")
        good = mock.Mock(status_code=200)
        good.json.return_value = {"ok": True, "result": {"message_id": 7}}
        with mock.patch.object(runner.requests, "post", side_effect=[bad, good]) as post:
            result = runner.send_message(42, "file_name_with_underscores and *stars*")
        self.assertEqual(result, {"ok": True, "result": {"message_id": 7}})
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("parse_mode", post.call_args_list[1].kwargs["json"])

    def test_success_needs_no_fallback(self):
        good = mock.Mock(status_code=200)
        good.json.return_value = {"ok": True}
        with mock.patch.object(runner.requests, "post", return_value=good) as post:
            self.assertEqual(runner.send_message(42, "hello"), {"ok": True})
        self.assertEqual(post.call_count, 1)


class EnvRedactionTests(unittest.TestCase):
    def test_secret_names_are_detected(self):
        self.assertTrue(runner._is_secret_env_name("TELEGRAM_BOT_TOKEN"))
        self.assertTrue(runner._is_secret_env_name("MY_API_KEY"))
        self.assertFalse(runner._is_secret_env_name("PATH"))

    def test_env_listing_redacts_secrets_but_shows_names(self):
        sent = {}
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "sekret", "PLAIN_VALUE": "visible"}), \
                mock.patch.object(runner, "send_large_text",
                                  side_effect=lambda cid, text, prefix="": sent.update(text=text)):
            self.assertTrue(runner.handle_system_commands(42, "env", "env"))
        self.assertIn("TELEGRAM_BOT_TOKEN=[redacted]", sent["text"])
        self.assertNotIn("sekret", sent["text"])
        self.assertIn("PLAIN_VALUE=visible", sent["text"])

    def test_env_single_secret_is_redacted(self):
        sent = []
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "sekret"}), \
                mock.patch.object(runner, "send_message", side_effect=lambda cid, text, **kw: sent.append(text)):
            self.assertTrue(runner.handle_system_commands(42, "env TELEGRAM_BOT_TOKEN", "env telegram_bot_token"))
        self.assertIn("[redacted]", sent[0])
        self.assertNotIn("sekret", sent[0])


class CommandRoutingTests(unittest.TestCase):
    """Verbs must match on a word boundary, not a bare prefix."""

    def test_lsof_is_not_ls(self):
        self.assertFalse(runner.handle_file_commands(42, "lsof -i :5000", "lsof -i :5000"))

    def test_treehouse_assignment_is_not_tree(self):
        self.assertFalse(runner.handle_file_commands(42, "treehouse = 5", "treehouse = 5"))

    def test_env_assignment_is_not_env_command(self):
        self.assertFalse(runner.handle_system_commands(42, "env = {}", "env = {}"))

    def test_real_verbs_still_route(self):
        with mock.patch.object(runner, "send_large_text"), \
                mock.patch.object(runner, "send_message"):
            self.assertTrue(runner.handle_file_commands(42, "ls", "ls"))
            self.assertTrue(runner.handle_file_commands(42, "tree", "tree"))
            self.assertTrue(runner.handle_system_commands(42, "env PATH", "env path"))


class LegacyWheelTests(unittest.TestCase):
    def test_amount_conversion_on_windows_units(self):
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            self.assertEqual(runner._legacy_scroll_units(3), 360)      # 3 notches
            self.assertEqual(runner._legacy_scroll_units(-300), -360)  # old units -> 3 notches
            self.assertEqual(runner._legacy_scroll_units(500), 480)    # old units -> 4 notches
            self.assertEqual(runner._legacy_scroll_units(0), 0)
            self.assertEqual(runner._legacy_scroll_units("junk"), 0)

    def test_amount_is_capped(self):
        with mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            self.assertEqual(runner._legacy_scroll_units(10 ** 9), 200 * 120)

    def test_telegram_scroll_uses_whole_notches(self):
        class Gui:
            def __init__(self):
                self.calls = []

            def scroll(self, amount):
                self.calls.append(amount)

        gui = Gui()
        with mock.patch.object(runner, "_ensure_pyautogui", return_value=gui), \
                mock.patch.object(runner, "send_message"), \
                mock.patch.object(runner, "WHEEL_UNITS_PER_NOTCH", 120):
            runner.do_mouse(42, "scroll", "up 3")
        self.assertEqual(gui.calls, [360])


class ClipboardTests(unittest.TestCase):
    def test_helper_uses_pyperclip_verbatim(self):
        copied = {}
        fake = types.SimpleNamespace(copy=lambda text: copied.update(text=text))
        with mock.patch.dict(sys.modules, {"pyperclip": fake}):
            self.assertTrue(runner._copy_text_to_clipboard("it's $HOME `x`"))
        self.assertEqual(copied["text"], "it's $HOME `x`")

    def test_helper_falls_back_to_clip_exe_without_shell(self):
        failing = types.SimpleNamespace(copy=mock.Mock(side_effect=RuntimeError("no")))
        done = mock.Mock(returncode=0)
        with mock.patch.dict(sys.modules, {"pyperclip": failing}), \
                mock.patch.object(runner.os, "name", "nt"), \
                mock.patch.object(runner.shutil, "which", return_value=r"C:\Windows\System32\clip.exe"), \
                mock.patch.object(runner.subprocess, "run", return_value=done) as run:
            self.assertTrue(runner._copy_text_to_clipboard("a'b $()`\"text"))
        args, kwargs = run.call_args
        self.assertEqual(args[0], [r"C:\Windows\System32\clip.exe"])
        self.assertEqual(kwargs["input"], "a'b $()`\"text")   # via stdin, never interpolated
        self.assertFalse(kwargs.get("shell", False))

    def test_helper_reports_total_failure(self):
        failing = types.SimpleNamespace(copy=mock.Mock(side_effect=RuntimeError("no")))
        broken_tk = types.SimpleNamespace(Tk=mock.Mock(side_effect=RuntimeError("no display")))
        with mock.patch.dict(sys.modules, {"pyperclip": failing, "tkinter": broken_tk}), \
                mock.patch.object(runner.os, "name", "posix"):
            self.assertFalse(runner._copy_text_to_clipboard("hello"))

    def test_do_type_falls_back_to_direct_typing_on_clipboard_failure(self):
        class Gui:
            def __init__(self):
                self.writes = []
                self.hotkeys = []

            def write(self, text, interval=0):
                self.writes.append(text)

            def press(self, key):
                pass

            def hotkey(self, *keys):
                self.hotkeys.append(keys)

        gui = Gui()
        sent = []
        with mock.patch.object(runner, "_ensure_pyautogui", return_value=gui), \
                mock.patch.object(runner, "_copy_text_to_clipboard", return_value=False), \
                mock.patch.object(runner, "send_message", side_effect=lambda cid, text, **kw: sent.append(text)):
            runner.do_type(42, "hello 'quoted' text", use_clipboard=True)
        self.assertEqual(gui.writes, ["hello 'quoted' text"])
        self.assertEqual(gui.hotkeys, [], "must not Ctrl+V a stale clipboard")
        self.assertTrue(any("Typed" in text for text in sent))

    def test_clip_set_reports_failure_instead_of_false_success(self):
        sent = []
        with mock.patch.object(runner, "_copy_text_to_clipboard", return_value=False), \
                mock.patch.object(runner, "send_message", side_effect=lambda cid, text, **kw: sent.append(text)):
            runner.do_clipboard(42, "set", "some text")
        self.assertTrue(any("failed" in text for text in sent))


class RunCommandTests(unittest.TestCase):
    def setUp(self):
        runner._clear_current_process(runner._snapshot_current_process())

    def test_clear_only_clears_own_process(self):
        first, second = mock.Mock(), mock.Mock()
        runner._set_current_process(first)
        runner._clear_current_process(second)
        self.assertIs(runner._snapshot_current_process(), first)
        runner._clear_current_process(first)
        self.assertIsNone(runner._snapshot_current_process())

    def test_timeout_kills_tree_and_removes_temp_file(self):
        proc = FakeProc(communicate_side_effect=[
            subprocess.TimeoutExpired("cmd", 300), ("partial output", None)])
        finished = threading.Event()
        sent = []
        with mock.patch.object(runner.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(runner, "terminate_process_tree") as kill_tree, \
                mock.patch.object(runner, "send_message",
                                  side_effect=lambda cid, text, **kw: (sent.append(text), finished.set())), \
                mock.patch.object(runner, "send_large_text"):
            runner.run_command(42, "print('hi')", is_python=True)
            self.assertTrue(finished.wait(timeout=5))
            fname = popen.call_args.args[0][1]
        kill_tree.assert_called_once_with(proc)
        self.assertTrue(any("timed out" in text for text in sent))
        self.assertTrue(wait_until(lambda: not os.path.exists(fname)),
                        "temp script must be removed on timeout too")
        self.assertTrue(wait_until(lambda: runner._snapshot_current_process() is None))

    def test_finish_does_not_clear_newer_process(self):
        release = threading.Event()
        proc = FakeProc(out="done", block=release)
        sent = []
        with mock.patch.object(runner.subprocess, "Popen", return_value=proc), \
                mock.patch.object(runner, "send_large_text",
                                  side_effect=lambda cid, text, **kw: sent.append(text)):
            runner.run_command(42, "echo done", is_python=False)
            self.assertTrue(wait_until(lambda: runner._snapshot_current_process() is proc))
            newer = mock.Mock()
            runner._set_current_process(newer)
            release.set()
            self.assertTrue(wait_until(lambda: sent))
        self.assertIs(runner._snapshot_current_process(), newer)
        runner._clear_current_process(newer)


class DownloadFileTests(unittest.TestCase):
    def _resp(self, chunks):
        cm = mock.MagicMock()
        stream = cm.__enter__.return_value
        stream.raise_for_status.return_value = None
        stream.iter_content.return_value = chunks
        return cm

    def _info_resp(self):
        resp = mock.Mock()
        resp.json.return_value = {"ok": True, "result": {"file_path": "x/y.txt"}}
        return resp

    def test_download_streams_and_does_not_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "y.txt").write_text("old")
            sent = []
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(runner.requests, "get",
                                       side_effect=[self._info_resp(), self._resp([b"ab", b"cd"])]), \
                        mock.patch.object(runner, "send_message",
                                          side_effect=lambda cid, text, **kw: sent.append(text)):
                    runner.download_file(42, "file-id", "y.txt")
            finally:
                os.chdir(old_cwd)
            self.assertEqual(Path(tmp, "y.txt").read_text(), "old")
            self.assertEqual(Path(tmp, "y (1).txt").read_bytes(), b"abcd")
            self.assertTrue(any("y (1).txt" in text and "4 bytes" in text for text in sent))

    def test_oversized_download_is_refused_and_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(runner, "MAX_TELEGRAM_DOWNLOAD_BYTES", 3), \
                        mock.patch.object(runner.requests, "get",
                                          side_effect=[self._info_resp(), self._resp([b"ab", b"cd"])]), \
                        mock.patch.object(runner, "send_message",
                                          side_effect=lambda cid, text, **kw: sent.append(text)):
                    runner.download_file(42, "file-id", "y.txt")
            finally:
                os.chdir(old_cwd)
            self.assertFalse(Path(tmp, "y.txt").exists())
            self.assertTrue(any("refused" in text for text in sent))


class SafeUnzipTests(unittest.TestCase):
    def _zip(self, path, members):
        with zipfile.ZipFile(path, "w") as z:
            for name, data in members:
                z.writestr(name, data)

    def test_normal_archive_extracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp, "a.zip")
            self._zip(archive, [("sub/b.txt", "hello")])
            dest = Path(tmp, "out")
            self.assertEqual(runner._safe_extract_zip(str(archive), str(dest)), 1)
            self.assertEqual((dest / "sub" / "b.txt").read_text(), "hello")

    def test_traversal_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp, "a.zip")
            self._zip(archive, [("../evil.txt", "boom")])
            with self.assertRaises(ValueError):
                runner._safe_extract_zip(str(archive), str(Path(tmp, "out")))
            self.assertFalse(Path(tmp, "evil.txt").exists())

    def test_symlink_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp, "a.zip")
            with zipfile.ZipFile(archive, "w") as z:
                info = zipfile.ZipInfo("link")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(info, "target")
            with self.assertRaises(ValueError):
                runner._safe_extract_zip(str(archive), str(Path(tmp, "out")))


class WgetCapTests(unittest.TestCase):
    def test_oversized_wget_is_refused_and_partial_file_removed(self):
        response = mock.Mock()
        response.iter_content.return_value = [b"ab", b"cd"]
        sent = []
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(runner, "MAX_WGET_BYTES", 3), \
                        mock.patch.object(runner.requests, "get", return_value=response), \
                        mock.patch.object(runner, "send_message",
                                          side_effect=lambda cid, text, **kw: sent.append(text)):
                    handled = runner.handle_file_commands(
                        42, "wget http://example.test/f.bin out.bin", "wget http://example.test/f.bin out.bin")
            finally:
                os.chdir(old_cwd)
            self.assertTrue(handled)
            self.assertFalse(Path(tmp, "out.bin").exists())
            self.assertTrue(any("refused" in text for text in sent))


class ScreenshotTests(unittest.TestCase):
    def test_hd_mode_uses_bytes_helper_and_cleans_up(self):
        calls = {}
        photo = {}

        def fake_helper(quality=40, width=854):
            calls.update(quality=quality, width=width)
            return b"JPEGDATA", 1280, 720

        def fake_photo(cid, path):
            photo["path"] = path
            photo["bytes"] = Path(path).read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(runner, "take_screenshot_bytes", side_effect=fake_helper), \
                        mock.patch.object(runner, "send_photo", side_effect=fake_photo), \
                        mock.patch.object(runner, "send_message"):
                    runner.take_screenshot(42, mode="screen hd")
            finally:
                os.chdir(old_cwd)
            self.assertEqual(calls, {"quality": 75, "width": 1280})
            self.assertTrue(photo["path"].endswith(".jpg"))
            self.assertEqual(photo["bytes"], b"JPEGDATA")
            self.assertFalse(Path(photo["path"]).exists() if photo["path"].startswith(tmp) else Path(tmp, photo["path"]).exists())


class PollingLoopTests(unittest.TestCase):
    def test_one_bad_update_does_not_drop_the_rest_of_the_batch(self):
        updates = [
            {"update_id": 10, "message": {"chat": {"id": 42}, "text": "ls"}},
            {"update_id": 11, "message": {"chat": {"id": 42}, "text": "livestream status"}},
        ]

        def resp(payload):
            result = mock.Mock()
            result.json.return_value = payload
            return result

        seen = []

        def handler(upd):
            seen.append(upd["update_id"])
            if upd["update_id"] == 10:
                raise RuntimeError("boom")

        with mock.patch.object(runner, "TOKEN", "test-token"), \
                mock.patch.object(runner.requests, "get",
                                  side_effect=[resp({"result": []}),
                                               resp({"result": updates}),
                                               KeyboardInterrupt()]), \
                mock.patch.object(runner, "_handle_telegram_update", side_effect=handler):
            with self.assertRaises(KeyboardInterrupt):
                runner.main()
        self.assertEqual(seen, [10, 11])


if __name__ == "__main__":
    unittest.main()
