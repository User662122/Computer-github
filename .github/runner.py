import requests
import subprocess
import tempfile
import time
import sys
import os
import glob
import threading
import signal
import re
import shutil
import platform
import zipfile
import pathlib
import functools
import math
import ctypes
import stat

from phonefs_service import PhoneFSService, child_environment, process_options, terminate_process_tree
import screen_delta

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")


def _parse_allowed_chat_id(raw):
    """Parse ALLOWED_CHAT_ID, failing with an actionable message.

    A non-numeric value (e.g. an @username pasted into the workflow input)
    used to crash the bot at import time with a bare ValueError traceback
    and no hint about which setting was wrong. The chat ID stays optional:
    this does not add any authentication requirement.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(
            f"ALLOWED_CHAT_ID must be a numeric Telegram chat ID, got {raw!r}. "
            "Copy the number (not an @username) the bot shows for your chat."
        ) from None


ALLOWED_CHAT_ID = _parse_allowed_chat_id(os.environ.get("ALLOWED_CHAT_ID"))

# Bounds for user-supplied downloads/extractions so one message cannot
# exhaust the ephemeral VM's memory or disk.
MAX_TELEGRAM_DOWNLOAD_BYTES = 20 * 1024 * 1024      # Telegram bot download ceiling
MAX_WGET_BYTES = 256 * 1024 * 1024
MAX_UNZIP_BYTES = 1024 * 1024 * 1024
MAX_UNZIP_MEMBERS = 10000
MAX_INPUT_TEXT_CHARS = 10000

_SECRET_ENV_EXACT = {
    "TELEGRAM_BOT_TOKEN", "ALLOWED_CHAT_ID", "GITHUB_TOKEN", "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
}
_SECRET_ENV_SUFFIXES = ("_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD", "_API_KEY")


def _is_secret_env_name(name):
    upper = str(name).upper()
    return upper in _SECRET_ENV_EXACT or upper.endswith(_SECRET_ENV_SUFFIXES)


def _env_value_for_display(name, value):
    """Redact credentials from `env` output; names stay visible for diagnosis."""
    return "[redacted]" if _is_secret_env_name(name) else value

BASE  = f"https://api.telegram.org/bot{TOKEN}"
TICK  = chr(96) * 3

current_process = None
_current_process_lock = threading.Lock()
livestream_proc = None
livestream_url = None
livestream_active = False
livestream_flask_started = False
livestream_server = None
livestream_tunnel_thread = None
livestream_stop_event = None
livestream_chat_id = None
livestream_lock = threading.RLock()
remote_operation_lock = threading.RLock()
SCREEN_W = 1920
SCREEN_H = 1080

# ---------- Telegram helpers ----------

def _response_json(response):
    """Best-effort JSON body; error responses (e.g. a proxy 502) may not be JSON."""
    try:
        return response.json()
    except Exception:
        return None


def send_message(chat_id, text, parse_mode='Markdown'):
    try:
        if not text:
            return
        # Telegram markdown escaping tricky, fallback to plain if fails
        if len(text) > 4000:
            text = text[:3900] + "\n...(truncated)"
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        r = requests.post(f"{BASE}/sendMessage", json=payload, timeout=15)
        if r.status_code == 200:
            return _response_json(r)
        if parse_mode:
            # Fall back without markdown, and return *that* response: the
            # old code discarded it and called r.json() on the failed first
            # response, losing the message when that body was not JSON.
            payload.pop("parse_mode", None)
            fallback = requests.post(f"{BASE}/sendMessage", json=payload, timeout=15)
            if fallback.status_code == 200:
                return _response_json(fallback)
            return _response_json(fallback) or _response_json(r)
        return _response_json(r)
    except Exception as e:
        print(f"[send error] {e}", flush=True)

def send_document(chat_id, file_path):
    try:
        if not os.path.exists(file_path):
            send_message(chat_id, f"Error: `{file_path}` not found.")
            return
        with open(file_path, 'rb') as f:
            return requests.post(f"{BASE}/sendDocument", data={"chat_id": chat_id}, files={"document": f}, timeout=60).json()
    except Exception as e:
        print(f"[send_doc error] {e}", flush=True)
        send_message(chat_id, f"Send document error: {e}")

def send_photo(chat_id, file_path):
    try:
        if not os.path.exists(file_path):
            send_message(chat_id, f"Photo not found: `{file_path}`")
            return
        with open(file_path, 'rb') as f:
            requests.post(f"{BASE}/sendPhoto", data={"chat_id": chat_id}, files={"photo": f}, timeout=30)
    except Exception as e:
        print(f"[send_photo error] {e}", flush=True)

def send_large_text(chat_id, text, prefix=""):
    """Send large output as message or document"""
    try:
        if not text:
            text = "(No output)"
        full = prefix + text if prefix else text
        if len(full) > 3800:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
                f.write(full)
                t_name = f.name
            send_document(chat_id, t_name)
            try: os.unlink(t_name)
            except Exception: pass
        elif TICK in full:
            # Fencing content that itself contains ``` breaks the code block;
            # send it unfenced (send_message falls back to plain on a 400).
            send_message(chat_id, full)
        else:
            send_message(chat_id, f"{TICK}\n{full}\n{TICK}")
    except Exception as e:
        send_message(chat_id, f"Error sending output: {e}")

def _unique_destination(file_name):
    """Return a path in the CWD that does not clobber an existing file."""
    if os.path.exists(file_name):
        stem, suffix = os.path.splitext(file_name)
        for index in range(1, 1000):
            candidate = f"{stem} ({index}){suffix}"
            if not os.path.exists(candidate):
                return candidate
    return file_name


def download_file(chat_id, file_id, file_name):
    try:
        file_name = os.path.basename(file_name or "")
        # sanitize: no separators, and never a bare "." / ".."
        file_name = file_name.replace("/", "_").replace("\\", "_").strip()
        if not file_name or file_name in (".", ".."):
            file_name = f"file_{int(time.time())}"
        file_info = requests.get(f"{BASE}/getFile", params={"file_id": file_id}, timeout=10).json()
        if not file_info.get("ok"):
            send_message(chat_id, f"Download failed: {file_info}")
            return
        url = f"https://api.telegram.org/file/bot{TOKEN}/{file_info['result']['file_path']}"
        destination = _unique_destination(file_name)
        total = 0
        oversized = False
        with requests.get(url, timeout=60, stream=True) as response:
            response.raise_for_status()
            with open(destination, 'wb') as f:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_TELEGRAM_DOWNLOAD_BYTES:
                        oversized = True
                        break
                    f.write(chunk)
        if oversized:
            try:
                os.unlink(destination)
            except OSError:
                pass
            send_message(chat_id, f"Download refused: file exceeds the {MAX_TELEGRAM_DOWNLOAD_BYTES}-byte limit.")
            return
        send_message(chat_id, f"Saved `{destination}` ({total} bytes) -> `{os.path.abspath(destination)}`")
    except Exception as e:
        send_message(chat_id, f"Download error: {e}")

def _set_current_process(process):
    global current_process
    with _current_process_lock:
        current_process = process


def _clear_current_process(process):
    """Clear the global only if it still points at *this* process.

    With two commands running, the first to finish used to null the global
    even though the second was still alive, leaving terminate/input blind.
    """
    global current_process
    if process is None:
        return
    with _current_process_lock:
        if current_process is process:
            current_process = None


def _snapshot_current_process():
    with _current_process_lock:
        return current_process


def _terminate_current_process():
    """Terminate the tracked process tree. Returns True if one was running."""
    process = _snapshot_current_process()
    if process is None or process.poll() is not None:
        _clear_current_process(process)
        return False
    terminate_process_tree(process)
    return True


def run_command(chat_id, cmd, is_python=False):
    def target():
        process = None
        fname = None
        try:
            if is_python:
                with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8") as f:
                    f.write(cmd)
                    fname = f.name
                p_cmd = [sys.executable, fname]
            else:
                p_cmd = cmd
            # shell=True for shell strings; stdin pipe kept for "input <text>".
            # process_options() puts POSIX children in their own session so
            # terminate_process_tree() can kill the whole tree, not just the
            # shell wrapper (which left pip/node/... orphaned).
            process = subprocess.Popen(p_cmd, shell=not is_python, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, stdin=subprocess.PIPE,
                                       text=True, cwd=os.getcwd(), bufsize=1,
                                       **process_options())
            _set_current_process(process)
            try:
                out, _ = process.communicate(timeout=300)
            except subprocess.TimeoutExpired:
                terminate_process_tree(process)
                try:
                    out, _ = process.communicate(timeout=5)
                except Exception:
                    out = ""
                send_message(chat_id, "Command timed out after 300s and was killed.")
                return
            res = (out or "").strip() or "(No output)"
            send_large_text(chat_id, res)
        except Exception as e:
            send_message(chat_id, f"Error: {e}")
        finally:
            if fname:
                try:
                    os.unlink(fname)
                except OSError:
                    pass
            _clear_current_process(process)
    threading.Thread(target=target, daemon=True).start()

# ---------- Screenshot ----------
def take_screenshot(chat_id, mode="normal"):
    """Screenshot, honouring the `screen hd` / `screen low` variants.

    The temp file is always removed (the old code leaked it on any error
    and collided when two screenshots landed in the same second).
    """
    mode = (mode or "normal").strip().lower()
    extension = ".jpg" if mode in ("screen hd", "hd", "screen low", "low") else ".png"
    filename = f"screenshot_{int(time.time())}_{threading.get_ident()}{extension}"
    try:
        if mode in ("screen hd", "hd"):
            data, _w, _h = take_screenshot_bytes(quality=75, width=1280)
            if data is None:
                raise RuntimeError("capture failed")
            with open(filename, 'wb') as f:
                f.write(data)
        elif mode in ("screen low", "low"):
            data, _w, _h = take_screenshot_bytes(quality=25, width=640)
            if data is None:
                raise RuntimeError("capture failed")
            with open(filename, 'wb') as f:
                f.write(data)
        else:
            import mss
            with mss.mss() as sct:
                sct.shot(output=filename)
        send_photo(chat_id, filename)
        send_message(chat_id, f"CWD: `{os.getcwd()}`")
    except Exception as e:
        send_message(chat_id, f"Screenshot error: {e}")
    finally:
        try:
            if os.path.exists(filename):
                os.remove(filename)
        except OSError:
            pass

def take_screenshot_bytes(quality=40, width=854):
    """Helper for livestream: returns jpeg bytes"""
    try:
        import mss
        import numpy as np
        import cv2
        with mss.mss() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            sct_img = sct.grab(monitor)
            frame = np.array(sct_img)
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
            h, w = frame.shape[:2]
            new_h = int(h * (width / w))
            frame_resized = cv2.resize(frame, (width, new_h))
            _, buffer = cv2.imencode(".jpg", frame_resized, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            return buffer.tobytes(), w, h
    except Exception as e:
        print(f"[screenshot_bytes] {e}")
        return None, 0, 0

# ---------- Input helpers (pyautogui based) ----------

def _ensure_pyautogui():
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.01
        return pyautogui
    except Exception as e:
        print(f"pyautogui import error: {e}")
        return None

def _copy_text_to_clipboard(text):
    """Copy *text* to the clipboard without shell interpolation.

    The old PowerShell fallback f-stringed the user's text into a
    shell=True command: quotes/dollar signs broke (or executed) and the
    code reported success anyway, so Ctrl+V pasted stale clipboard
    contents. clip.exe reads stdin and needs no quoting at all; pyperclip
    and tkinter remain as fallbacks. Returns True only on real success.
    """
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception:
        pass
    if os.name == 'nt':
        clip = shutil.which("clip.exe") or shutil.which("clip")
        if clip:
            try:
                result = subprocess.run([clip], input=text, text=True,
                                        capture_output=True, timeout=10,
                                        env=child_environment())
                if result.returncode == 0:
                    return True
            except Exception:
                pass
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
        return True
    except Exception:
        return False


def do_type(chat_id, text, use_clipboard=False):
    """Robust typing: supports unicode, long text, special chars"""
    if not text:
        send_message(chat_id, "Usage: `type <text>` - types text into active window\nAliases: `paste <text>`, `typepaste <text>` uses clipboard for reliability")
        return
    try:
        pyautogui = _ensure_pyautogui()
        if not pyautogui:
            send_message(chat_id, "pyautogui not available")
            return
        # For long text or unicode or if user explicitly wants clipboard
        needs_clipboard = use_clipboard or len(text) > 120 or any(ord(c) > 127 for c in text) or "\n" in text
        if needs_clipboard:
            if _copy_text_to_clipboard(text):
                time.sleep(0.2)
                pyautogui.hotkey('ctrl', 'v')
                time.sleep(0.2)
                send_message(chat_id, f"Pasted {len(text)} chars via clipboard")
                return
            print("clipboard copy failed for all backends, trying direct type", flush=True)
        # Direct typing with interval for reliability
        # pyautogui.write handles \n as enter? Better split
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                pyautogui.write(line, interval=0.01)
            if i < len(lines) - 1:
                pyautogui.press('enter')
                time.sleep(0.05)
        send_message(chat_id, f"Typed {len(text)} chars")
    except Exception as e:
        send_message(chat_id, f"Type error: {e}")

def do_key(chat_id, combo):
    """Press keys / hotkeys. Combo like 'enter', 'ctrl+c', 'alt+f4', 'win+r', 'ctrl+shift+t'"""
    if not combo:
        send_message(chat_id, "Usage: `press <key>` or `key <key>`\nExamples:\n- `press enter`\n- `press ctrl+c`\n- `press alt+f4`\n- `press win+r`\n- `press f5`\nSpecial keys: enter, tab, esc, backspace, delete, up/down/left/right, home, end, pageup/pagedown, f1..f12, win, printscreen")
        return
    try:
        pyautogui = _ensure_pyautogui()
        if not pyautogui:
            send_message(chat_id, "pyautogui not available")
            return
        # Normalize combo: split by + and lower
        parts = [p.strip().lower() for p in re.split(r'\+', combo) if p.strip()]
        # Map aliases
        key_map = {
            "return": "enter", "esc": "escape", "del": "delete", "ins": "insert",
            "pgup": "pageup", "pgdn": "pagedown", "prtsc": "printscreen", "apps": "apps",
            "cmd": "win", "windows": "win", "super": "win", "option": "alt"
        }
        normalized = [key_map.get(k, k) for k in parts]
        # Validate keys: pyautogui has KEY_NAMES
        if len(normalized) == 1:
            pyautogui.press(normalized[0])
        else:
            pyautogui.hotkey(*normalized)
        send_message(chat_id, f"Pressed `{combo}`")
    except Exception as e:
        send_message(chat_id, f"Key error `{combo}`: {e}")

def do_mouse(chat_id, action, args_text):
    """Mouse controls: click, rightclick, double, move, drag, scroll, pos"""
    try:
        pyautogui = _ensure_pyautogui()
        if not pyautogui:
            send_message(chat_id, "pyautogui not available")
            return
        action = action.lower()
        args = args_text.strip() if args_text else ""
        if action in ("pos", "position", "where", "mousepos"):
            x, y = pyautogui.position()
            w, h = pyautogui.size()
            send_message(chat_id, f"Mouse at ({x}, {y}) | Screen {w}x{h} | CWD `{os.getcwd()}`")
            return
        if action == "move":
            m = re.findall(r'-?\d+', args)
            if len(m) >= 2:
                x, y = int(m[0]), int(m[1])
                pyautogui.moveTo(x, y, duration=0.2)
                send_message(chat_id, f"Moved to ({x}, {y})")
            else:
                send_message(chat_id, "Usage: `move <x> <y>` e.g. `move 500 300`")
            return
        if action in ("click", "leftclick"):
            # Check if args has coordinates like "100 200"
            m = re.findall(r'-?\d+', args)
            if len(m) >= 2:
                x, y = int(m[0]), int(m[1])
                # Optional button count? default single
                pyautogui.click(x, y)
                send_message(chat_id, f"Clicked at ({x}, {y})")
            elif args:
                # Try UI automation by name
                ui_automation(chat_id, "click", args)
            else:
                # click current position
                pyautogui.click()
                send_message(chat_id, "Clicked at current position")
            return
        if action in ("rclick", "rightclick", "right_click"):
            m = re.findall(r'-?\d+', args)
            if len(m) >= 2:
                x, y = int(m[0]), int(m[1])
                pyautogui.rightClick(x, y)
                send_message(chat_id, f"Right-clicked at ({x}, {y})")
            elif args:
                # fallback: try to find control then right click? Use pyautogui right click at current?
                # For now just right click current
                pyautogui.rightClick()
                send_message(chat_id, f"Right-clicked (searched `{args}` not precise, clicked current)")
            else:
                pyautogui.rightClick()
                send_message(chat_id, "Right-clicked")
            return
        if action in ("doubleclick", "dclick", "double_click", "double click"):
            m = re.findall(r'-?\d+', args)
            if len(m) >= 2:
                x, y = int(m[0]), int(m[1])
                pyautogui.doubleClick(x, y)
                send_message(chat_id, f"Double-clicked at ({x}, {y})")
            elif args and not re.match(r'^\d', args):
                ui_automation(chat_id, "double_click", args)
            else:
                pyautogui.doubleClick()
                send_message(chat_id, "Double-clicked")
            return
        if action == "drag":
            m = re.findall(r'-?\d+', args)
            if len(m) == 4:
                x1, y1, x2, y2 = map(int, m)
                pyautogui.moveTo(x1, y1, duration=0.1)
                pyautogui.dragTo(x2, y2, duration=0.5, button='left')
                send_message(chat_id, f"Dragged from ({x1},{y1}) to ({x2},{y2})")
            elif len(m) == 2:
                x, y = map(int, m)
                pyautogui.dragTo(x, y, duration=0.5, button='left')
                send_message(chat_id, f"Dragged to ({x},{y})")
            else:
                send_message(chat_id, "Usage: `drag <x1> <y1> <x2> <y2>` or `drag <x> <y>`")
            return
        if action in ("scroll", "wheel"):
            # args like "500", "-500", "up 3", "down 5"
            if not args:
                send_message(chat_id, "Usage: `scroll <amount>` (positive up, negative down) or `scroll up 500` / `scroll down 500`")
                return
            arg_low = args.lower()
            if "up" in arg_low:
                m = re.findall(r'-?\d+', args)
                amount = int(m[0]) if m else 500
                pyautogui.scroll(_legacy_scroll_units(amount))
                send_message(chat_id, f"Scrolled up {amount}")
            elif "down" in arg_low:
                m = re.findall(r'-?\d+', args)
                amount = int(m[0]) if m else 500
                pyautogui.scroll(_legacy_scroll_units(-abs(amount)))
                send_message(chat_id, f"Scrolled down {amount}")
            else:
                m = re.findall(r'-?\d+', args)
                if m:
                    amount = int(m[0])
                    pyautogui.scroll(_legacy_scroll_units(amount))
                    send_message(chat_id, f"Scrolled {amount}")
                else:
                    send_message(chat_id, "Invalid scroll amount")
            return
        if action in ("hold", "mousedown"):
            pyautogui.mouseDown()
            send_message(chat_id, "Mouse down")
            return
        if action in ("release", "mouseup"):
            pyautogui.mouseUp()
            send_message(chat_id, "Mouse up")
            return
        send_message(chat_id, f"Unknown mouse action `{action}`. Try: click, rclick, doubleclick, move, drag, scroll, pos")
    except Exception as e:
        send_message(chat_id, f"Mouse error `{action} {args_text}`: {e}")

def do_clipboard(chat_id, action, text=None):
    try:
        if action == "get":
            copied = None
            try:
                import pyperclip
                copied = pyperclip.paste()
            except Exception:
                pass
            if copied is None:
                try:
                    import tkinter
                    r = tkinter.Tk()
                    r.withdraw()
                    copied = r.clipboard_get()
                    r.destroy()
                except Exception as e:
                    copied = f"(clipboard unavailable: {e})"
            if os.name == 'nt' and (copied is None or "unavailable" in str(copied)):
                try:
                    out = subprocess.check_output(["powershell", "-NoProfile", "-Command", "Get-Clipboard"], text=True, timeout=5)
                    copied = out.strip()
                except Exception: pass
            send_large_text(chat_id, copied or "(empty)", prefix="Clipboard:\n")
        elif action == "set":
            if text is None:
                send_message(chat_id, "Usage: `clip set <text>` or `copyclip <text>`")
                return
            if _copy_text_to_clipboard(text):
                send_message(chat_id, f"Clipboard set ({len(text)} chars)")
            else:
                send_message(chat_id, "Clipboard set failed: no clipboard backend available.")
        elif action == "clear":
            do_clipboard(chat_id, "set", "")
    except Exception as e:
        send_message(chat_id, f"Clipboard error: {e}")

# ---------- File helpers ----------
def _safe_extract_zip(archive_path, destination):
    """Extract *archive_path* under *destination* with explicit safety checks.

    zipfile already sanitizes ".." and absolute names, but it happily
    extracts symlink entries and unbounded data (zip bombs overwriting
    files). Validate each member here: reject absolute/traversal names
    and symlinks, enforce member-count and total-size caps, and confirm
    the resolved target stays inside the destination. Returns the
    number of files written.
    """
    root = pathlib.Path(destination).resolve()
    root.mkdir(parents=True, exist_ok=True)
    written = 0
    total_bytes = 0
    with zipfile.ZipFile(archive_path, 'r') as z:
        members = z.infolist()
        if len(members) > MAX_UNZIP_MEMBERS:
            raise ValueError(f"archive has {len(members)} members (limit {MAX_UNZIP_MEMBERS})")
        for info in members:
            name = info.filename.replace("\\", "/")
            if not name:
                continue
            mode_word = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode_word):
                raise ValueError(f"refusing to extract symlink member: {info.filename}")
            parts = [part for part in pathlib.PurePosixPath(name).parts if part not in ("", ".")]
            if pathlib.PurePosixPath(name).is_absolute() or ".." in parts:
                raise ValueError(f"refusing unsafe archive path: {info.filename}")
            target = root.joinpath(*parts).resolve() if parts else root
            if target != root and root not in target.parents:
                raise ValueError(f"archive member escapes destination: {info.filename}")
            if info.is_dir() or name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            total_bytes += info.file_size
            if total_bytes > MAX_UNZIP_BYTES:
                raise ValueError(f"uncompressed size exceeds the {MAX_UNZIP_BYTES}-byte limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as source, open(target, 'wb') as out:
                shutil.copyfileobj(source, out, length=1024 * 1024)
            written += 1
    return written


def handle_file_commands(chat_id, orig_text, text_lower):
    """Returns True if handled, else False"""
    # pwd / cwd
    if text_lower in ("pwd", "cwd", "where", "whereami", "dir pwd"):
        send_message(chat_id, f"CWD: `{os.getcwd()}`\nFiles: {len(os.listdir('.'))} items")
        return True
    # ls / dir / ll
    if text_lower in ("ls", "ll", "list", "files") or text_lower.startswith(("ls ", "ls\t", "dir ", "ll ")):
        # parse path
        arg = ""
        if text_lower.startswith("ls"):
            arg = orig_text[2:].strip()
        elif text_lower.startswith("dir "):
            arg = orig_text[4:].strip()
        elif text_lower.startswith("ll"):
            arg = orig_text[2:].strip()
        target = arg.strip('\"\'') if arg else "."
        try:
            if not os.path.exists(target):
                send_message(chat_id, f"Path not found: `{target}`")
                return True
            if os.path.isfile(target):
                st = os.stat(target)
                send_message(chat_id, f"File: `{target}`\nSize: {st.st_size} bytes\nModified: {time.ctime(st.st_mtime)}")
                return True
            items = os.listdir(target)
            # detailed
            lines = []
            for it in sorted(items)[:200]:
                p = os.path.join(target, it)
                try:
                    st = os.stat(p)
                    typ = "DIR " if os.path.isdir(p) else "FILE"
                    size = st.st_size if os.path.isfile(p) else "-"
                    lines.append(f"{typ} {size:>10}  {it}")
                except Exception:
                    lines.append(f"???? {it}")
            if not lines:
                lines = ["(empty)"]
            header = f"Listing `{os.path.abspath(target)}` ({len(items)} items):\n"
            body = "\n".join(lines)
            if len(items) > 200:
                body += f"\n... and {len(items)-200} more"
            send_large_text(chat_id, header + body)
        except Exception as e:
            send_message(chat_id, f"ls error: {e}")
        return True
    if text_lower.startswith("cat ") or text_lower.startswith("read ") or text_lower.startswith("show ") or text_lower.startswith("typefile "):
        # cat file
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'') if " " in orig_text else ""
        if not arg:
            send_message(chat_id, "Usage: `cat <file>`")
            return True
        try:
            if not os.path.exists(arg):
                send_message(chat_id, f"File not found: `{arg}`")
                return True
            if os.path.isdir(arg):
                send_message(chat_id, f"`{arg}` is a directory, use `ls {arg}`")
                return True
            size = os.path.getsize(arg)
            if size > 2*1024*1024:
                send_message(chat_id, f"File too large ({size} bytes), sending as document...")
                send_document(chat_id, arg)
                return True
            with open(arg, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read(8000)
                if len(content) == 8000:
                    content += "\n...(truncated, use `get <file>` for full file)"
            send_large_text(chat_id, content, prefix=f"File `{arg}`:\n")
        except Exception as e:
            send_message(chat_id, f"cat error: {e}")
        return True
    if text_lower.startswith("get ") or text_lower.startswith("download ") or text_lower.startswith("send ") or text_lower.startswith("share ") or text_lower.startswith("fetch "):
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'') if " " in orig_text else ""
        if not arg:
            send_message(chat_id, "Usage: `get <file>` - sends file to chat")
            return True
        try:
            if not os.path.exists(arg):
                # try glob
                matches = glob.glob(arg)
                if matches:
                    for m in matches[:5]:
                        send_document(chat_id, m)
                    if len(matches) > 5:
                        send_message(chat_id, f"Sent 5 of {len(matches)} matches")
                else:
                    send_message(chat_id, f"File not found: `{arg}`")
                return True
            if os.path.isdir(arg):
                # zip directory and send
                clean = arg.rstrip('/\\')
                zip_name = f"{os.path.basename(clean)}.zip"
                shutil.make_archive(zip_name.replace('.zip',''), 'zip', arg)
                send_document(chat_id, zip_name.replace('.zip','') + '.zip')
                try: os.remove(zip_name.replace('.zip','') + '.zip')
                except Exception: pass
                return True
            send_document(chat_id, arg)
        except Exception as e:
            send_message(chat_id, f"get error: {e}")
        return True
    if text_lower.startswith("mkdir "):
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'')
        try:
            os.makedirs(arg, exist_ok=True)
            send_message(chat_id, f"Created directory `{arg}`")
        except Exception as e:
            send_message(chat_id, f"mkdir error: {e}")
        return True
    if text_lower.startswith("touch "):
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'')
        try:
            pathlib.Path(arg).touch(exist_ok=True)
            send_message(chat_id, f"Touched `{arg}`")
        except Exception as e:
            send_message(chat_id, f"touch error: {e}")
        return True
    if text_lower.startswith("rm ") or text_lower.startswith("del ") or text_lower.startswith("remove "):
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'')
        if not arg:
            send_message(chat_id, "Usage: `rm <file_or_dir>`")
            return True
        # safety: prevent rm / or rm -rf /
        if arg.strip() in ("/", "C:\\", "C:/", ".", ".."):
            send_message(chat_id, "Refusing to delete that path")
            return True
        try:
            if os.path.isdir(arg) and not os.path.islink(arg):
                shutil.rmtree(arg)
                send_message(chat_id, f"Removed directory `{arg}`")
            elif os.path.exists(arg):
                os.remove(arg)
                send_message(chat_id, f"Removed `{arg}`")
            else:
                # glob?
                matches = glob.glob(arg)
                if matches:
                    for m in matches:
                        if os.path.isdir(m):
                            shutil.rmtree(m)
                        else:
                            os.remove(m)
                    send_message(chat_id, f"Removed {len(matches)} items matching `{arg}`")
                else:
                    send_message(chat_id, f"Not found: `{arg}`")
        except Exception as e:
            send_message(chat_id, f"rm error: {e}")
        return True
    if text_lower.startswith("rmdir "):
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'')
        try:
            os.rmdir(arg)
            send_message(chat_id, f"Removed directory `{arg}`")
        except Exception as e:
            send_message(chat_id, f"rmdir error: {e}")
        return True
    if text_lower.startswith("mv ") or text_lower.startswith("move "):
        parts = orig_text.split(" ", 2)
        if len(parts) < 3:
            # try split by space but allow quoted?
            send_message(chat_id, "Usage: `mv <src> <dst>`")
            return True
        # Better split preserving quotes? Simplistic.
        # Use shlex?
        import shlex
        try:
            toks = shlex.split(orig_text)
            src, dst = toks[1], toks[2]
        except Exception:
            src, dst = parts[1], parts[2]
        try:
            shutil.move(src, dst)
            send_message(chat_id, f"Moved `{src}` -> `{dst}`")
        except Exception as e:
            send_message(chat_id, f"mv error: {e}")
        return True
    if text_lower.startswith("cp ") or text_lower.startswith("copy "):
        import shlex
        try:
            toks = shlex.split(orig_text)
            if len(toks) < 3:
                send_message(chat_id, "Usage: `cp <src> <dst>`")
                return True
            src, dst = toks[1], toks[2]
        except Exception:
            parts = orig_text.split(" ", 2)
            src, dst = parts[1], parts[2]
        try:
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            send_message(chat_id, f"Copied `{src}` -> `{dst}`")
        except Exception as e:
            send_message(chat_id, f"cp error: {e}")
        return True
    if text_lower.startswith("write "):
        # write <file> <content> or write <file>\n<content>
        rest = orig_text[6:].strip()
        if not rest:
            send_message(chat_id, "Usage: `write <file> <content>`\nExample: `write notes.txt Hello world`")
            return True
        # split first token as file, rest as content
        # Use shlex to handle quoted filename?
        import shlex
        try:
            toks = shlex.split(rest)
            if len(toks) >= 1:
                fname = toks[0]
                # find fname position in rest to get content preserving spaces
                idx = rest.find(fname)
                content_start = idx + len(fname)
                content = rest[content_start:].lstrip()
                # If content was quoted, shlex already unquoted? Better reconstruct: if len(toks)>1 join remainder
                if not content and len(toks) > 1:
                    content = " ".join(toks[1:])
            else:
                send_message(chat_id, "Invalid write syntax")
                return True
        except Exception:
            parts = rest.split(" ", 1)
            fname = parts[0]
            content = parts[1] if len(parts) > 1 else ""
        # handle \n escape
        content = content.replace("\\n", "\n")
        try:
            os.makedirs(os.path.dirname(fname) or ".", exist_ok=True)
            with open(fname, 'w', encoding='utf-8') as f:
                f.write(content)
            send_message(chat_id, f"Wrote {len(content)} chars to `{fname}`")
        except Exception as e:
            send_message(chat_id, f"write error: {e}")
        return True
    if text_lower.startswith("append "):
        rest = orig_text[7:].strip()
        if not rest:
            send_message(chat_id, "Usage: `append <file> <content>`")
            return True
        import shlex
        try:
            toks = shlex.split(rest)
            fname = toks[0]
            idx = rest.find(fname)
            content = rest[idx+len(fname):].lstrip()
            if not content and len(toks) > 1:
                content = " ".join(toks[1:])
        except Exception:
            parts = rest.split(" ", 1)
            fname = parts[0]
            content = parts[1] if len(parts)>1 else ""
        content = content.replace("\\n", "\n")
        try:
            with open(fname, 'a', encoding='utf-8') as f:
                f.write(content)
            send_message(chat_id, f"Appended {len(content)} chars to `{fname}`")
        except Exception as e:
            send_message(chat_id, f"append error: {e}")
        return True
    if text_lower.startswith("edit "):
        # show file for editing hint
        arg = orig_text.split(" ", 1)[1].strip().strip('\"\'')
        try:
            with open(arg, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read(4000)
            send_message(chat_id, f"Editing `{arg}` - current content (first 4000 chars):\n{TICK}\n{content}\n{TICK}\nUse `write {arg} <new content>` to overwrite.")
        except Exception as e:
            send_message(chat_id, f"edit error: {e}")
        return True
    if text_lower.startswith("find "):
        # find <pattern> [path]
        rest = orig_text[5:].strip()
        if not rest:
            send_message(chat_id, "Usage: `find <pattern> [path]` e.g. `find *.py .`")
            return True
        parts = rest.split()
        pattern = parts[0]
        path = parts[1] if len(parts) > 1 else "."
        try:
            matches = []
            for root, dirs, files in os.walk(path):
                for f in files:
                    if glob.fnmatch.fnmatch(f, pattern) or pattern.lower() in f.lower():
                        matches.append(os.path.join(root, f))
                        if len(matches) >= 100:
                            break
                if len(matches) >= 100:
                    break
            if matches:
                send_large_text(chat_id, "\n".join(matches), prefix=f"Found {len(matches)} matches for `{pattern}` in `{path}`:\n")
            else:
                send_message(chat_id, f"No matches for `{pattern}` in `{path}`")
        except Exception as e:
            send_message(chat_id, f"find error: {e}")
        return True
    if text_lower == "tree" or text_lower.startswith(("tree ", "tree\t")):
        arg = orig_text[4:].strip().strip('\"\'') or "."
        try:
            lines = []
            max_depth = 3
            # Check if arg includes depth e.g. "tree . 2"
            parts = arg.split()
            path = parts[0] if parts else "."
            if len(parts) > 1 and parts[1].isdigit():
                max_depth = int(parts[1])
                path = parts[0]
            elif arg.isdigit():
                max_depth = int(arg)
                path = "."
            else:
                path = arg if arg else "."
            def walk(p, prefix="", depth=0):
                if depth > max_depth:
                    return
                try:
                    items = sorted(os.listdir(p))
                except Exception:
                    return
                for i, it in enumerate(items[:80]):
                    is_last = i == len(items)-1
                    full = os.path.join(p, it)
                    connector = "└── " if is_last else "├── "
                    lines.append(prefix + connector + it + ("/" if os.path.isdir(full) else ""))
                    if os.path.isdir(full) and depth < max_depth:
                        extension = "    " if is_last else "│   "
                        walk(full, prefix+extension, depth+1)
                    if len(lines) >= 200:
                        break
            lines.append(path)
            walk(path)
            send_large_text(chat_id, "\n".join(lines[:200]))
        except Exception as e:
            send_message(chat_id, f"tree error: {e}")
        return True
    if text_lower in ("du", "disk", "df", "disk usage") or text_lower.startswith("du ") or text_lower.startswith("df ") or text_lower.startswith("du\t"):
        arg = ""
        if " " in text_lower:
            arg = orig_text.split(" ",1)[1].strip().strip('\"\'')
        target = arg if arg else "."
        try:
            total, used, free = shutil.disk_usage(target if os.path.exists(target) else ".")
            def fmt(b): 
                for unit in ['B','KB','MB','GB','TB']:
                    if b < 1024: return f"{b:.1f}{unit}"
                    b/=1024
                return f"{b:.1f}PB"
            info = f"Disk usage for `{os.path.abspath(target)}`:\nTotal: {fmt(total)}\nUsed: {fmt(used)}\nFree: {fmt(free)}"
            # also cwd size?
            try:
                size = 0
                for dirpath, dirnames, filenames in os.walk(target if os.path.isdir(target) else "."):
                    for f in filenames:
                        fp = os.path.join(dirpath, f)
                        try: size+=os.path.getsize(fp)
                        except Exception: pass
                    if size > 500*1024*1024: break
                info += f"\nFolder size: {fmt(size)}"
            except Exception: pass
            send_message(chat_id, info)
        except Exception as e:
            send_message(chat_id, f"du error: {e}")
        return True
    if text_lower.startswith("zip "):
        rest = orig_text[4:].strip()
        if not rest:
            send_message(chat_id, "Usage: `zip <src> [dst.zip]`")
            return True
        import shlex
        try:
            toks = shlex.split(rest)
            src = toks[0]
            dst = toks[1] if len(toks)>1 else (src.rstrip('/\\') + ".zip")
        except Exception:
            parts = rest.split()
            src = parts[0]
            dst = parts[1] if len(parts)>1 else src + ".zip"
        try:
            if os.path.isdir(src):
                shutil.make_archive(dst.replace('.zip',''), 'zip', os.path.dirname(src) or ".", os.path.basename(src))
            else:
                with zipfile.ZipFile(dst, 'w') as z:
                    z.write(src)
            send_message(chat_id, f"Zipped `{src}` -> `{dst}` ({os.path.getsize(dst)} bytes)")
            # optionally send?
        except Exception as e:
            send_message(chat_id, f"zip error: {e}")
        return True
    if text_lower.startswith("unzip "):
        rest = orig_text[6:].strip()
        if not rest:
            send_message(chat_id, "Usage: `unzip <archive.zip> [dst_dir]`")
            return True
        import shlex
        try:
            toks = shlex.split(rest)
            src = toks[0]
            dst = toks[1] if len(toks)>1 else "."
        except Exception:
            parts = rest.split()
            src = parts[0]
            dst = parts[1] if len(parts)>1 else "."
        try:
            extracted = _safe_extract_zip(src, dst)
            send_message(chat_id, f"Unzipped `{src}` -> `{dst}` ({extracted} files)")
        except Exception as e:
            send_message(chat_id, f"unzip error: {e}")
        return True
    if text_lower.startswith("wget ") or text_lower.startswith("curl ") or text_lower.startswith("download url "):
        # wget <url> [outfile]
        rest = orig_text.split(" ",1)[1].strip() if " " in orig_text else ""
        if not rest:
            send_message(chat_id, "Usage: `wget <url> [output_file]`")
            return True
        parts = rest.split()
        url = parts[0]
        out = parts[1] if len(parts)>1 else os.path.basename(url.split("?")[0]) or "downloaded_file"
        out = out.strip('\"\'')
        try:
            send_message(chat_id, f"Downloading `{url}` -> `{out}`...")
            r = requests.get(url, stream=True, timeout=60)
            r.raise_for_status()
            total = 0
            oversized = False
            with open(out, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        total += len(chunk)
                        if total > MAX_WGET_BYTES:
                            oversized = True
                            break
                        f.write(chunk)
            if oversized:
                try:
                    os.unlink(out)
                except OSError:
                    pass
                send_message(chat_id, f"Download refused: exceeds the {MAX_WGET_BYTES}-byte limit.")
                return True
            send_message(chat_id, f"Downloaded `{out}` ({total} bytes)")
        except Exception as e:
            send_message(chat_id, f"wget error: {e}")
        return True
    if text_lower.startswith("cd "):
        arg = orig_text[3:].strip().strip('\"\'')
        if not arg:
            arg = os.path.expanduser("~")
        try:
            os.chdir(arg)
            send_message(chat_id, f"CWD: `{os.getcwd()}`")
        except Exception as e:
            send_message(chat_id, f"cd error: {e}")
        return True
    return False

def handle_system_commands(chat_id, orig_text, text_lower):
    if text_lower in ("ps", "tasks", "processes", "top", "tasklist"):
        try:
            # try psutil first
            lines = []
            try:
                import psutil
                procs = list(psutil.process_iter(['pid','name','cpu_percent','memory_info']))
                # sort by memory
                procs = sorted(procs, key=lambda p: (p.info['memory_info'].rss if p.info['memory_info'] else 0), reverse=True)[:40]
                for p in procs:
                    try:
                        rss = p.info['memory_info'].rss // (1024*1024) if p.info['memory_info'] else 0
                        lines.append(f"{p.info['pid']:>6} {rss:>5}MB {p.info['name']}")
                    except Exception: pass
                header = f"Top processes ({len(procs)}):\nPID   MEM   NAME\n"
                send_large_text(chat_id, header + "\n".join(lines))
                return True
            except Exception:
                pass
            # fallback to tasklist / ps
            if os.name == 'nt':
                out = subprocess.check_output("tasklist", shell=True, text=True, timeout=10)
            else:
                out = subprocess.check_output("ps aux | head -n 50", shell=True, text=True, timeout=10)
            send_large_text(chat_id, out)
        except Exception as e:
            send_message(chat_id, f"ps error: {e}")
        return True
    if text_lower.startswith("kill "):
        arg = orig_text[5:].strip()
        if not arg:
            send_message(chat_id, "Usage: `kill <pid_or_name>`")
            return True
        try:
            # try pid numeric
            if arg.isdigit():
                pid = int(arg)
                if os.name == 'nt':
                    subprocess.run(f"taskkill /PID {pid} /F", shell=True)
                else:
                    os.kill(pid, signal.SIGTERM)
                send_message(chat_id, f"Killed PID {pid}")
            else:
                # kill by name
                if os.name == 'nt':
                    subprocess.run(f'taskkill /IM \"{arg}\" /F', shell=True)
                else:
                    subprocess.run(f"pkill -f {arg}", shell=True)
                send_message(chat_id, f"Killed `{arg}`")
        except Exception as e:
            send_message(chat_id, f"kill error: {e}")
        return True
    if text_lower.startswith("killall "):
        arg = orig_text[8:].strip()
        try:
            if os.name == 'nt':
                subprocess.run(f'taskkill /IM \"{arg}\" /F', shell=True)
            else:
                subprocess.run(f"pkill -f {arg}", shell=True)
            send_message(chat_id, f"Killed all `{arg}`")
        except Exception as e:
            send_message(chat_id, f"killall error: {e}")
        return True
    if text_lower in ("sysinfo", "info", "stats", "status", "system", "neofetch", "sys"):
        try:
            info = []
            info.append(f"System: {platform.system()} {platform.release()} {platform.version()}")
            info.append(f"Machine: {platform.machine()} {platform.processor()}")
            info.append(f"Python: {platform.python_version()} | CWD: {os.getcwd()}")
            info.append(f"Hostname: {platform.node()} | User: {os.environ.get('USERNAME') or os.environ.get('USER')}")
            try:
                import psutil
                mem = psutil.virtual_memory()
                info.append(f"RAM: {mem.total//(1024*1024)}MB total, {mem.available//(1024*1024)}MB avail ({mem.percent}% used)")
                info.append(f"CPU: {psutil.cpu_percent(interval=1)}% | Cores: {psutil.cpu_count()}")
                disk = psutil.disk_usage('.')
                info.append(f"Disk: {disk.total//(1024*1024*1024)}GB total, {disk.free//(1024*1024*1024)}GB free ({disk.percent}% used)")
                boot = time.ctime(psutil.boot_time())
                info.append(f"Boot: {boot}")
            except Exception:
                pass
            try:
                total, used, free = shutil.disk_usage(".")
                info.append(f"Disk (shutil): {total//(1024*1024*1024)}GB total {free//(1024*1024*1024)}GB free")
            except Exception: pass
            info.append(f"Env PATH entries: {len(os.environ.get('PATH','').split(os.pathsep))}")
            send_large_text(chat_id, "\n".join(info))
        except Exception as e:
            send_message(chat_id, f"sysinfo error: {e}")
        return True
    if text_lower == "env" or text_lower.startswith(("env ", "env\t")):
        arg = orig_text[3:].strip()
        if arg and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", arg):
            # Not a variable name (e.g. the Python assignment `env = {}`):
            # fall through so it can run as Python instead of an env lookup.
            return False
        try:
            if arg:
                val = os.environ.get(arg) or os.environ.get(arg.upper()) or "(not set)"
                if _is_secret_env_name(arg):
                    val = "[redacted]"
                send_message(chat_id, f"`{arg}` = `{val}`")
            else:
                lines = [f"{k}={_env_value_for_display(k, v)}" for k, v in sorted(os.environ.items())]
                send_large_text(chat_id, "\n".join(lines), prefix="Environment:\n")
        except Exception as e:
            send_message(chat_id, f"env error: {e}")
        return True
    if text_lower in ("uptime", "up", "boot time"):
        try:
            import psutil
            boot = psutil.boot_time()
            up = time.time() - boot
            hrs = up // 3600
            mins = (up % 3600)//60
            send_message(chat_id, f"Uptime: {int(hrs)}h {int(mins)}m | Boot: {time.ctime(boot)}")
        except Exception:
            try:
                out = subprocess.check_output("uptime", shell=True, text=True, timeout=5)
                send_message(chat_id, out)
            except Exception as e:
                send_message(chat_id, f"uptime error: {e}")
        return True
    if text_lower in ("whoami", "hostname", "date", "time", "id"):
        try:
            if text_lower == "whoami":
                out = subprocess.check_output("whoami", shell=True, text=True, timeout=5)
                send_message(chat_id, f"`{out.strip()}`")
            elif text_lower == "hostname":
                send_message(chat_id, f"`{platform.node()}`")
            elif text_lower in ("date", "time"):
                send_message(chat_id, f"`{time.ctime()}`")
            else:
                out = subprocess.check_output(text_lower, shell=True, text=True, timeout=5)
                send_large_text(chat_id, out)
        except Exception as e:
            send_message(chat_id, f"error: {e}")
        return True
    if text_lower.startswith("ip ") or text_lower in ("ip", "ipconfig", "ifconfig", "network"):
        try:
            if os.name == 'nt':
                out = subprocess.check_output("ipconfig", shell=True, text=True, timeout=10)
            else:
                out = subprocess.check_output("ip addr; echo ---; hostname -I", shell=True, text=True, timeout=10)
            send_large_text(chat_id, out)
        except Exception as e:
            send_message(chat_id, f"network error: {e}")
        return True
    if text_lower in ("reboot", "restart", "shutdown"):
        send_message(chat_id, f"`{text_lower}` requested - not executed automatically for safety. Use `/shutdown /r /t 0` or `/reboot` via shell if needed.")
        return True
    return False

def handle_window_commands(chat_id, orig_text, text_lower):
    # apps already handled elsewhere, but keep here for unified
    if text_lower == "apps":
        ui_automation(chat_id, "available_apps", "list")
        return True
    if text_lower in ("opened apps", "opened", "windows", "winlist", "tasklist windows", "list windows"):
        # Enhanced window list via pyautogui + uiautomation
        try:
            # Try uiautomation first
            if os.name == 'nt':
                import uiautomation as auto
                root = auto.GetRootControl()
                wins = [w.Name for w in root.GetChildren() if w.Name]
                if wins:
                    send_message(chat_id, "Opened Apps:\\n" + "\\n".join(wins[:80]))
                    return True
        except Exception: pass
        try:
            import pyautogui
            titles = pyautogui.getAllTitles() if hasattr(pyautogui, 'getAllTitles') else []
            if titles:
                filtered = [t for t in titles if t.strip()]
                send_message(chat_id, "Windows:\\n" + "\\n".join(filtered[:80]))
                return True
        except Exception: pass
        ui_automation(chat_id, "opened_apps")
        return True
    if text_lower.startswith("open "):
        ui_automation(chat_id, "available_apps", orig_text[5:].strip())
        return True
    if text_lower.startswith("browser ") or text_lower.startswith("openurl ") or text_lower.startswith("open url "):
        # browser <url>
        arg = orig_text.split(" ",1)[1].strip() if " " in orig_text else ""
        if not arg:
            send_message(chat_id, "Usage: `browser <url>` e.g. `browser https://google.com`")
            return True
        if not arg.startswith("http"):
            arg = "https://" + arg
        try:
            import webbrowser
            webbrowser.open(arg)
            send_message(chat_id, f"Opened browser `{arg}`")
        except Exception:
            try:
                if os.name == 'nt':
                    os.startfile(arg)
                else:
                    subprocess.Popen(["xdg-open", arg])
                send_message(chat_id, f"Opened `{arg}`")
            except Exception as e:
                send_message(chat_id, f"browser error: {e}")
        return True
    if text_lower.startswith("focus ") or text_lower.startswith("activate ") or text_lower.startswith("switch "):
        target = orig_text.split(" ",1)[1].strip() if " " in orig_text else ""
        if not target:
            send_message(chat_id, "Usage: `focus <window name>`")
            return True
        try:
            found = False
            if os.name == 'nt':
                import uiautomation as auto
                root = auto.GetRootControl()
                def find_and_focus(ctrl, name):
                    nonlocal found
                    if found: return
                    if name.lower() in (ctrl.Name or "").lower() and ctrl.ControlTypeName == "WindowControl":
                        try:
                            ctrl.SetFocus()
                            found = True
                            return
                        except Exception: pass
                    for child in ctrl.GetChildren():
                        find_and_focus(child, name)
                        if found: return
                find_and_focus(root, target)
            if not found:
                # try pyautogui getWindows
                try:
                    import pyautogui
                    wins = pyautogui.getAllWindows() if hasattr(pyautogui, 'getAllWindows') else []
                    for w in wins:
                        if target.lower() in w.title.lower():
                            w.activate()
                            found = True
                            break
                except Exception: pass
            if found:
                send_message(chat_id, f"Focused `{target}`")
            else:
                send_message(chat_id, f"Window `{target}` not found. Use `windows` to list.")
        except Exception as e:
            send_message(chat_id, f"focus error: {e}")
        return True
    if text_lower.startswith("close ") or text_lower.startswith("killwindow "):
        target = orig_text.split(" ",1)[1].strip() if " " in orig_text else ""
        try:
            # try Alt+F4 if focused window matches, else find window and close via uiautomation
            if target:
                # try to focus then close
                handle_window_commands(chat_id, f"focus {target}", f"focus {target.lower()}")
                time.sleep(0.5)
            pyautogui = _ensure_pyautogui()
            if pyautogui:
                pyautogui.hotkey('alt', 'f4')
                send_message(chat_id, f"Sent Alt+F4 to close `{target or 'active window'}`")
            else:
                send_message(chat_id, "pyautogui not available")
        except Exception as e:
            send_message(chat_id, f"close error: {e}")
        return True
    if text_lower in ("minimize", "maximize", "min", "max"):
        try:
            pyautogui = _ensure_pyautogui()
            if not pyautogui:
                return True
            if text_lower in ("minimize", "min"):
                pyautogui.hotkey('win', 'down')
                send_message(chat_id, "Minimized (Win+Down)")
            else:
                pyautogui.hotkey('win', 'up')
                send_message(chat_id, "Maximized (Win+Up)")
        except Exception as e:
            send_message(chat_id, f"window error: {e}")
        return True
    if text_lower.startswith("minimize ") or text_lower.startswith("maximize "):
        # minimize window <name>
        send_message(chat_id, "Tip: `minimize`/`maximize` works on active window. First `focus <window>` then `minimize`.")
        # still try
        try:
            pyautogui = _ensure_pyautogui()
            action = "minimize" if text_lower.startswith("minimize") else "maximize"
            target = orig_text.split(" ",1)[1].strip()
            # focus then action
            if target:
                handle_window_commands(chat_id, f"focus {target}", f"focus {target.lower()}")
                time.sleep(0.5)
            if pyautogui:
                if action == "minimize":
                    pyautogui.hotkey('win', 'down')
                else:
                    pyautogui.hotkey('win', 'up')
                send_message(chat_id, f"{action.capitalize()}d `{target}`")
        except Exception as e:
            send_message(chat_id, f"error: {e}")
        return True
    return False

# ---------- UI Automation (original extended) ----------
def ui_automation(chat_id, action, params=None):
    if os.name != 'nt':
        send_message(chat_id, "UI Automation only supported on Windows.")
        return
    try:
        import uiautomation as auto
        import pyautogui
        root = auto.GetRootControl()

        if action == "opened_apps":
            wins = [w.Name for w in root.GetChildren() if w.Name]
            send_message(chat_id, "Opened Apps:\\n" + "\\n".join(wins[:80]) if wins else "No windows found")
            return

        elif action == "available_apps":
            apps = {}
            try:
                for path in [os.path.join(os.environ['USERPROFILE'], 'Desktop'), r'C:\\Users\\Public\\Desktop']:
                    if os.path.exists(path):
                        for f in os.listdir(path):
                            if f.endswith('.lnk'):
                                apps[f.replace('.lnk', '').lower()] = os.path.join(path, f)
                for path in [os.path.join(os.environ.get('AppData', ''), r'Microsoft\\Windows\\Start Menu\\Programs'),
                             r'C:\\ProgramData\\Microsoft\\Windows\\Start Menu\\Programs']:
                    if os.path.exists(path):
                        for root_dir, dirs, files in os.walk(path):
                            for f in files:
                                if f.endswith('.lnk'):
                                    apps[f.replace('.lnk', '').lower()] = os.path.join(root_dir, f)
            except Exception:
                pass
            if params == "list":
                res = sorted([k.capitalize() for k in apps.keys()])
                header = "Available Apps (first 100):\\n"
                body = "\\n".join(res[:100]) if res else "None found"
                # also add common system apps
                body += "\\n\\nTip: `open <app>` e.g. `open notepad`, `open chrome`"
                send_message(chat_id, header + body)
            else:
                target = params.lower()
                match = apps.get(target)
                if not match:
                    common = {"paint": "mspaint", "notepad": "notepad", "calc": "calc", "cmd": "cmd", "explorer": "explorer", "chrome": "chrome", "edge": "msedge", "firefox": "firefox", "code": "code", "vscode": "code", "word": "winword", "excel": "excel"}
                    match = common.get(target)
                if match:
                    try:
                        os.startfile(match) if os.path.exists(match) else subprocess.Popen(match, shell=True)
                        send_message(chat_id, f"Opening `{params}`...")
                    except Exception:
                        try: subprocess.Popen(match, shell=True); send_message(chat_id, f"Opening `{params}`...")
                        except Exception as e2: send_message(chat_id, f"Failed to open `{params}`: {e2}")
                else:
                    # try start via shell directly
                    try:
                        subprocess.Popen(params, shell=True)
                        send_message(chat_id, f"Trying to open `{params}` via shell...")
                    except Exception:
                        send_message(chat_id, f"Could not find app `{params}`. Try `apps` to list.")

        elif action == "list_buttons":
            curr_win = auto.GetForegroundControl()
            while curr_win and curr_win.ControlTypeName != "WindowControl":
                curr_win = curr_win.GetParentControl()
            if not curr_win:
                send_message(chat_id, "No active window found. Click on a window first.")
                return
            controls = []
            def find_controls(ctrl, depth=0):
                if depth > 8:
                    return
                interactive_types = ["ButtonControl", "MenuItemControl", "ListItemControl", "TreeItemControl", "TabItemControl", "HyperlinkControl", "SplitButtonControl", "CheckBoxControl", "RadioButtonControl", "EditControl", "ComboBoxControl"]
                if ctrl.ControlTypeName in interactive_types:
                    if ctrl.Name:
                        controls.append(f"{ctrl.ControlTypeName[:-7]}: {ctrl.Name}")
                if len(controls) > 200:
                    return
                for child in ctrl.GetChildren():
                    find_controls(child, depth + 1)
            find_controls(curr_win)
            unique_controls = sorted(list(set(controls)))
            res = "\\n".join(unique_controls[:100])
            send_message(chat_id, f"Controls in `{curr_win.Name}` ({len(unique_controls)}):\\n" + (res or "No controls found. Try clicking a different window."))

        elif action == "click" or action == "double_click":
            def perform_action(ctrl, target):
                if target.lower() in (ctrl.Name or "").lower():
                    try:
                        if action == "click":
                            ctrl.Click()
                        else:
                            ctrl.DoubleClick()
                        return True
                    except Exception: pass
                for child in ctrl.GetChildren():
                    if perform_action(child, target):
                        return True
                return False
            if perform_action(root, params):
                send_message(chat_id, f"{'Clicked' if action == 'click' else 'Double-clicked'} `{params}`")
            else:
                send_message(chat_id, f"Could not find control `{params}`. Use `buttons` to list, or `click 100 200` for coordinates.")

        elif action == "press":
            try:
                pyautogui.hotkey(*params.split("+"))
                send_message(chat_id, f"Pressed `{params}`")
            except Exception as e:
                send_message(chat_id, f"Press error: {e}")

        elif action == "type":
            try:
                pyautogui.write(params)
                send_message(chat_id, f"Typed `{params}`")
            except Exception as e:
                send_message(chat_id, f"Type error: {e}")

    except Exception as e:
        send_message(chat_id, f"UI Error: {e}")

# ---------- Livestream + automatic PhoneFS ----------
def _find_cloudflared():
    for candidate in ("cloudflared", "cloudflared.exe", r"C:\Windows\System32\cloudflared.exe",
                      "/usr/local/bin/cloudflared", "/usr/bin/cloudflared"):
        found = shutil.which(candidate)
        if found:
            return found
        if os.path.isfile(candidate):
            return candidate
    return "cloudflared"


def _is_port_open(port=5000, host="127.0.0.1", timeout=1):
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


phonefs_service = PhoneFSService(
    notify=lambda chat_id, text: send_message(chat_id, text, parse_mode=None),
    cloudflared=_find_cloudflared,
    desktop_url=lambda: livestream_url,
)


def _remote_chat_allowed(chat_id, claim=False):
    """Never give an active session's links/password to a different chat."""
    global livestream_chat_id
    with livestream_lock:
        allowed = livestream_chat_id is None or livestream_chat_id == chat_id
        if allowed and claim:
            livestream_chat_id = chat_id
    if not allowed:
        send_message(chat_id, "Remote access is controlled by another Telegram chat; links and credentials are private.", parse_mode=None)
    return allowed


# A quick tunnel's public URL is printed before Cloudflare can route to the
# connector. Announcing it at that instant is what made a link show a 502 (or a
# dead connection) on the phone even though the VM was sharing fine. The URL is
# therefore only handed to Telegram after it actually answers through the
# public hostname, and the same check keeps running afterwards so a link that
# stops working is replaced instead of being left in the chat.
TUNNEL_READY_TIMEOUT = 160.0     # per URL: wait for the hostname to answer
TUNNEL_READY_INTERVAL = 2.0      # between readiness probes
TUNNEL_PROBE_TIMEOUT = 5.0       # one HEAD request
TUNNEL_HEALTH_INTERVAL = 45.0    # liveness checks once the link is live
TUNNEL_MAX_DEAD_CHECKS = 4       # consecutive failures before the link is replaced
TUNNEL_FAILURES_BEFORE_NOTICE = 3  # failed launches before the chat is told


def _probe_screen_url(url, timeout=TUNNEL_PROBE_TIMEOUT):
    """Fetch ``url`` and report (works, why not).

    A quick tunnel can be perfectly healthy locally while its hostname still
    answers 502/530 or drops the TLS handshake. Only the viewer page proves the
    whole path (Cloudflare edge, connector, port 5000) works, and only a
    marker rendered by this code proves the answer came from *our* server and
    not from another host that reuses the quick-tunnel hostname.
    """
    url = (url or "").strip()
    if not url:
        return False, "no URL"
    try:
        response = requests.get(url, timeout=timeout, allow_redirects=True,
                                headers={"User-Agent": "telegram-code-runner/probe"})
    except Exception as exc:          # 502/530 and a broken handshake land here
        return False, f"no answer from Cloudflare ({exc.__class__.__name__})"
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    if "GitHub-VM-Remote-Desktop" not in (response.text or ""):
        return False, "answered, but not with this viewer"
    return True, "reachable"


def _tunnel_probe(url, timeout=TUNNEL_PROBE_TIMEOUT):
    """Boolean form used by the health loop and the status command."""
    return _probe_screen_url(url, timeout=timeout)[0]


def _wait_for_tunnel(process, url, stop_event, timeout=TUNNEL_READY_TIMEOUT):
    """Wait until the public URL answers, it dies, or the session stops."""
    deadline = time.monotonic() + timeout
    while not stop_event.is_set():
        if process is not None and process.poll() is not None:
            return False, f"cloudflared exited ({process.poll()})"
        if _tunnel_probe(url):
            return True, None
        if time.monotonic() >= deadline:
            break
        stop_event.wait(TUNNEL_READY_INTERVAL)     # never a bare sleep: stop is instant
    return False, _probe_screen_url(url)[1]


def _announce_screen_url(chat_id, url):
    send_message(chat_id,
        f"Screen sharing online (local port 5000): {url}\n"
        "Open on phone/PC for full mouse and keyboard control.\n"
        "The link was checked from the public internet, so it should load on the first try.\n"
        "If you ever see a 502 or a stuck page, wait a few seconds and refresh; "
        "the link is also re-checked automatically.\n\n"
        + phonefs_service.status_text(chat_id), parse_mode=None)


def _start_desktop_tunnel(chat_id, stop_event):
    global livestream_tunnel_thread
    with livestream_lock:
        if stop_event.is_set() or stop_event is not livestream_stop_event:
            return
        if livestream_tunnel_thread and livestream_tunnel_thread.is_alive():
            return
        livestream_tunnel_thread = threading.Thread(
            target=run_tunnel_with_autorestart, args=(chat_id, stop_event),
            daemon=True, name="Screen tunnel",
        )
        livestream_tunnel_thread.start()


def run_tunnel_with_autorestart(chat_id, stop_event):
    """One supervisor per screen session; old threads cannot restart a new session."""
    global livestream_proc, livestream_url
    import queue
    attempt = 0
    failures = 0
    while not stop_event.is_set():
        attempt += 1
        process = None
        logs = []
        try:
            for _ in range(15):
                if stop_event.is_set():
                    return
                if _is_port_open(5000):
                    break
                stop_event.wait(1)
            else:
                raise RuntimeError("Screen web server is not responding on port 5000")

            cfd = _find_cloudflared()
            origin = "http://127.0.0.1:5000"
            # Preserve the previously working plain command first; use HTTP/2
            # on retries for networks that block QUIC.
            commands = [
                [cfd, "tunnel", "--url", origin],
                [cfd, "tunnel", "--url", "http://localhost:5000"],
                [cfd, "tunnel", "--url", origin, "--protocol", "http2"],
                [cfd, "tunnel", "--url", origin, "--loglevel", "debug"],
                [cfd, "tunnel", "--url", origin, "--no-autoupdate"],
            ]
            command = commands[(attempt - 1) % len(commands)]
            env = child_environment()
            env.update(TUNNEL_ORIGIN_CERT="", FORCE_COLOR="0", CLOUDFLARED_NO_AUTOUPDATE="1")
            with livestream_lock:
                if stop_event.is_set() or stop_event is not livestream_stop_event:
                    return
                print(f"[screen tunnel] Starting: {' '.join(command)}", flush=True)
                process = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    env=env, **process_options(),
                )
                livestream_proc = process
                livestream_url = None

            output = queue.Queue()

            def pump(stream, output_queue):
                try:
                    for line in stream:
                        output_queue.put(line)
                finally:
                    output_queue.put(None)

            threading.Thread(target=pump, args=(process.stdout, output), daemon=True).start()

            url = None
            deadline = time.monotonic() + 40
            # Phase 1: cloudflared has to print a quick-tunnel hostname.
            while not stop_event.is_set() and url is None:
                try:
                    line = output.get(timeout=0.5)
                except queue.Empty:
                    line = None
                if line:
                    clean = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', line.strip())
                    logs.append(clean)
                    logs = logs[-30:]
                    # The screen URL itself grants control; raw cloudflared
                    # output belongs only in the owning chat's diagnostics.
                    match = re.search(r'https://[a-zA-Z0-9-]+\.trycloudflare\.com', clean)
                    if match and process.poll() is None:
                        url = match.group(0)
                        print("[screen tunnel] URL obtained; verifying it from the outside", flush=True)
                        break
                code = process.poll()
                if code is not None:
                    raise RuntimeError(f"Screen tunnel disconnected (exit {code})")
                if time.monotonic() >= deadline:
                    raise RuntimeError("No screen tunnel URL after 40 seconds")

            # Phase 2: the hostname is printed, not necessarily reachable. Only
            # announce a link that answers through Cloudflare, otherwise the
            # phone opens a 502/stuck page (the symptom users report).
            ready, why = _wait_for_tunnel(process, url, stop_event)
            if not ready:
                raise RuntimeError(f"Screen link {url} is not reachable ({why})")
            with livestream_lock:
                if stop_event.is_set() or stop_event is not livestream_stop_event:
                    return
                livestream_url = url
                failures = 0
                print("[screen tunnel] Link verified; notifying the owning Telegram chat", flush=True)
                _announce_screen_url(chat_id, livestream_url)

            # Phase 3: keep watching the public link. A quick tunnel can lose its
            # connector (network hiccup, Cloudflare eviction) while the process
            # stays alive; without this the chat would keep a dead link.
            misses = 0
            while not stop_event.is_set():
                deadline = time.monotonic() + TUNNEL_HEALTH_INTERVAL
                while not stop_event.is_set() and time.monotonic() < deadline:
                    if not output.empty():        # drain so the pipe cannot fill
                        try:
                            output.get_nowait()
                        except queue.Empty:
                            pass
                    code = process.poll()
                    if code is not None:
                        raise RuntimeError(f"Screen tunnel disconnected (exit {code})")
                    if stop_event.wait(1):
                        return
                if process.poll() is not None:
                    raise RuntimeError("Screen tunnel disconnected during health check")
                if _tunnel_probe(url):
                    misses = 0                # one good answer clears the streak
                    continue
                misses += 1
                if misses >= TUNNEL_MAX_DEAD_CHECKS:
                    raise RuntimeError(f"Screen link {url} stopped answering; opening a new one")
        except Exception as exc:
            if not stop_event.is_set():
                failures += 1
                detail = "\n".join(logs)[-1800:]
                if failures <= TUNNEL_FAILURES_BEFORE_NOTICE:
                    send_message(chat_id,
                        f"Screen tunnel: {exc}. Retrying (attempt {attempt}).\n{detail}\n"
                        "PhoneFS is independent. Use livestream status for both services.", parse_mode=None)
                print(f"[screen tunnel] attempt {attempt} failed: {exc}", flush=True)
        finally:
            terminate_process_tree(process)
            if process and process.stdout:
                process.stdout.close()
            with livestream_lock:
                if stop_event is livestream_stop_event:
                    livestream_proc = None
                    livestream_url = None
        if stop_event.wait(5):
            return


# ---------- Remote-desktop viewer, scroll and zoom plumbing ----------

DESKTOP_CLIENT_FILE = pathlib.Path(__file__).resolve().with_name("desktop_client.html")


def _desktop_client_html():
    """Read the browser viewer that sits next to this script.

    The page is read per request (it is small) so edits take effect without
    restarting a six-hour workflow run; a short cache avoids re-reading it for
    every reconnect of a phone.
    """
    try:
        stat = DESKTOP_CLIENT_FILE.stat()
    except OSError as exc:
        raise FileNotFoundError(str(DESKTOP_CLIENT_FILE)) from exc
    key = (stat.st_mtime_ns, stat.st_size)
    cached = getattr(_desktop_client_html, "_cache", None)
    if cached and cached[0] == key:
        return cached[1]
    page = DESKTOP_CLIENT_FILE.read_text(encoding="utf-8")
    _desktop_client_html._cache = (key, page)
    return page


# Windows wheel notches are 120 units (WHEEL_DELTA) per click, while
# pyautogui.scroll() counts clicks. A swipe is pixel-based, so these constants
# decide how far one notch moves the page.
WHEEL_DELTA = 120
# PyAutoGUI hands its `clicks` argument straight to mouse_event()'s dwData, and
# Windows only turns the wheel for multiples of WHEEL_DELTA (120). Passing the
# notch count itself (1..8 here) is one 120th of a notch, which Windows drops
# without any error -- that is why swiping never scrolled anything even though
# the requests succeeded. Other platforms take line counts, so they use 1.
WHEEL_UNITS_PER_NOTCH = WHEEL_DELTA if sys.platform.startswith("win") else 1
DESKTOP_NOTCH_PIXELS = 100.0   # desktop pixels scrolled by one wheel notch
WHEEL_ACCEL_PIXELS = 900.0     # fast flicks get a little extra distance
WHEEL_MAX_NOTCHES = 8          # cap per request so a flick stays smooth
ZOOM_STEP = 1.25               # Ctrl +/- step for the desktop zoom
ZOOM_MAX = 500                 # percent


class _ScrollFlinger:
    """Turn swipe pixels into wheel notches, keeping the remainder.

    Wheel messages are integers, so a small swipe would round to nothing and
    a fast one would jitter if every touch move produced its own event. The
    leftover fraction is carried into the next move, which makes a slow drag
    scroll the same distance as a quick flick.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.carry_x = 0.0
        self.carry_y = 0.0
        self.pending = []      # [(notches_x, notches_y)] for the wheel thread

    def reset(self):
        with self.lock:
            self.carry_x = 0.0
            self.carry_y = 0.0
            self.pending = []

    def feed(self, dx_pixels, dy_pixels, scale=1.0, reset=False):
        """Queue wheel movement for a swipe of dx/dy *desktop* pixels."""
        with self.lock:
            if reset:
                self.carry_x = 0.0
                self.carry_y = 0.0
                self.pending = []
            try:
                dx = float(dx_pixels or 0) * (scale or 1.0)
                dy = float(dy_pixels or 0) * (scale or 1.0)
            except (TypeError, ValueError):
                return []
            if not math.isfinite(dx) or not math.isfinite(dy):
                return []
            # A laggy pointer can report one huge jump; ignore the absurd part.
            dx = max(-4000.0, min(4000.0, dx))
            dy = max(-4000.0, min(4000.0, dy))
            speed = math.hypot(dx, dy)
            accel = 1.0 + min(speed, WHEEL_ACCEL_PIXELS) / WHEEL_ACCEL_PIXELS * 0.6
            self.carry_x += dx / DESKTOP_NOTCH_PIXELS * accel
            self.carry_y += dy / DESKTOP_NOTCH_PIXELS * accel
            nx = int(self.carry_x)          # truncates toward zero, keeps sign
            ny = int(self.carry_y)
            nx = max(-WHEEL_MAX_NOTCHES, min(WHEEL_MAX_NOTCHES, nx))
            ny = max(-WHEEL_MAX_NOTCHES, min(WHEEL_MAX_NOTCHES, ny))
            if nx:
                self.carry_x -= nx
            if ny:
                self.carry_y -= ny
            # Do not keep a surplus beyond the cap: the wheel would keep
            # turning after the finger stopped (rubber-band feeling).
            self.carry_x = max(-0.999, min(0.999, self.carry_x))
            self.carry_y = max(-0.999, min(0.999, self.carry_y))
            steps = []
            # Both axes in one step when they share a sign, so a diagonal
            # swipe is one wheel event instead of two.
            shared = min(abs(nx), abs(ny))
            if nx and ny and shared and (nx > 0) == (ny > 0):
                sx, sy = (1 if nx > 0 else -1), (1 if ny > 0 else -1)
                steps.append((sx * shared, sy * shared))
                nx -= sx * shared
                ny -= sy * shared
            if nx:
                steps.append((nx, 0))
            if ny:
                steps.append((0, ny))
            self.pending.extend(steps)
            return steps

    def take(self):
        with self.lock:
            pending, self.pending = self.pending, []
            return pending

    def peek(self):
        with self.lock:
            return list(self.pending)


_scroll_flinger = _ScrollFlinger()


def _safe_scale(value, default=1.0):
    """Sanitise the viewer's zoom compensation factor."""
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(scale) or scale <= 0:
        return default
    return max(0.25, min(4.0, scale))


def _wheel_units(notches):
    """Convert wheel notches into the units the platform's wheel call expects.

    Windows measures wheel movement in WHEEL_DELTA (120) units and PyAutoGUI
    forwards the value untouched, so a notch count has to be scaled up before
    it reaches mouse_event(): 1, 2 or 8 on their own are a fraction of a notch
    and Windows silently ignores them (this is what made swipes do nothing).
    """
    try:
        count = int(notches)
    except (TypeError, ValueError):
        return 0
    if not count:
        return 0
    return count * WHEEL_UNITS_PER_NOTCH


def _legacy_scroll_units(amount):
    """Convert a legacy scroll *amount* to wheel units for pyautogui.scroll().

    Two conventions exist in the wild and both must keep working on
    Windows (where pyautogui forwards the value straight to mouse_event
    dwData and only multiples of WHEEL_DELTA=120 turn the wheel):

    * small values are notch counts (`scroll up 3` -> 3 notches), and
    * large values (>= 120) are already wheel units from older callers
      (`scroll up 500`, the HTTP {"amount": 300} form) -> round to the
      nearest whole notch, preserving their historical magnitude.

    On other platforms pyautogui takes notch/line counts, so the value is
    passed through (capped in both cases so a stray huge number cannot
    fling the viewport).
    """
    try:
        value = int(float(amount))
    except (TypeError, ValueError):
        return 0
    if not value:
        return 0
    if WHEEL_UNITS_PER_NOTCH == WHEEL_DELTA and abs(value) >= WHEEL_DELTA:
        notches = int(abs(value) / WHEEL_DELTA + 0.5)
        notches = notches if value > 0 else -notches
    else:
        notches = value
    notches = max(-200, min(200, notches))
    return _wheel_units(notches)


def _scroll_wheel_worker(flinger):
    """Replay queued steps as wheel events, never blocking the HTTP handler.

    pyautogui.scroll() takes ~10 ms; issuing several per touch move inside the
    request handler would lag the UI and stall the live stream. One worker
    keeps the order but costs a single thread.
    """
    while True:
        if not flinger.peek():
            time.sleep(0.004)
            continue
        pyautogui = _ensure_pyautogui()
        if not pyautogui:
            # Keep the steps queued (take() first used to drop them on the
            # floor whenever the backend was briefly unavailable).
            time.sleep(0.2)
            continue
        steps = flinger.take()
        for nx, ny in steps:
            try:
                if nx and hasattr(pyautogui, "hscroll"):
                    # Horizontal swipes scroll sideways; combined with a
                    # vertical step this is a diagonal swipe.
                    pyautogui.hscroll(_wheel_units(nx))
                if ny:
                    # pyautogui: positive scrolls up, negative scrolls down.
                    # The notch count is scaled to wheel units here: bare
                    # notches are below WHEEL_DELTA and Windows drops them.
                    pyautogui.scroll(_wheel_units(ny))
            except Exception as exc:      # keep the worker alive
                print(f"[scroll] {exc}")
                time.sleep(0.05)


# Serialises "move the pointer, then turn the wheel" so two phones swiping at
# the same time cannot interleave their moves and scroll the wrong window.
_scroll_target_lock = threading.RLock()

_scroll_worker_thread = None
_scroll_worker_lock = threading.Lock()


def _ensure_scroll_worker():
    global _scroll_worker_thread
    with _scroll_worker_lock:
        if _scroll_worker_thread and _scroll_worker_thread.is_alive():
            return _scroll_worker_thread
        _scroll_worker_thread = threading.Thread(
            target=_scroll_wheel_worker, args=(_scroll_flinger,),
            daemon=True, name="Remote scroll wheel")
        _scroll_worker_thread.start()
        return _scroll_worker_thread


# ---- Desktop zoom (Telegram commands / explicit viewer request) ----
#
# Pinching is handled inside the browser: it is instant and keeps the whole
# desktop crisp. When the user asks Telegram, or the viewer requests it, the
# VM desktop itself is zoomed: the Windows Magnifier API first, otherwise
# Ctrl+plus / Ctrl+minus / Ctrl+0 in the focused app.

_zoom_state = {"percent": 100.0, "magnifier": False}
_zoom_lock = threading.RLock()


def _zoom_percent():
    with _zoom_lock:
        return _zoom_state["percent"]


def _zoom_reset_state():
    with _zoom_lock:
        _zoom_state["percent"] = 100.0
        _zoom_state["magnifier"] = False


def _zoom_windows_magnifier(percent):
    """Set the Windows Magnifier level (100 = normal) through its API."""
    if platform.system() != "Windows":
        return False
    try:
        mag = ctypes.windll.Magnification
        level = ctypes.c_float(percent / 100.0)
        return bool(mag.MagSetFullscreenTransform(level, 0, 0))
    except Exception as exc:
        print(f"[zoom] magnifier {exc}")
        return False


def _zoom_set_percent(percent=None, direction=None, step=ZOOM_STEP, use_magnifier=True):
    """Zoom the VM desktop. Returns the resulting percentage, or None."""
    pyautogui = _ensure_pyautogui()
    if not pyautogui:
        return None
    with _zoom_lock:
        current = _zoom_state["percent"]
    if percent is not None:
        target = float(percent)
    elif direction == "in":
        target = current * step
    elif direction == "out":
        target = current / step
    else:
        target = 100.0
    target = max(10.0, min(float(ZOOM_MAX), target))
    steps = int(round(abs(target - current) / max(1.0, (step - 1.0) * 100.0)))
    steps = max(1, min(60, steps)) if abs(target - current) >= 0.5 else 0
    applied_api = False
    if use_magnifier and platform.system() == "Windows":
        applied_api = _zoom_windows_magnifier(target)
    if not applied_api and steps:
        # Windows apps use the numpad keys for Ctrl+plus / Ctrl+minus.
        key_in, key_out = ("add", "subtract") if platform.system() == "Windows" else ("+", "-")
        try:
            if abs(target - 100.0) < 0.5:
                pyautogui.hotkey("ctrl", "0")        # "actual size"
            else:
                key = key_in if target > current else key_out
                for _ in range(steps):
                    pyautogui.hotkey("ctrl", key)
        except Exception as exc:
            print(f"[zoom] {exc}")
    with _zoom_lock:
        _zoom_state["percent"] = target
        _zoom_state["magnifier"] = applied_api
    return round(target)


def do_zoom(chat_id, args=""):
    """Telegram entry point: `zoom in`, `zoom out`, `zoom 150`, `zoom reset`."""
    arg = (args or "").strip().lower()
    if arg in ("reset", "100", "off", "stop", "normal", "1", "fit"):
        result = _zoom_set_percent(percent=100)
        send_message(chat_id, "Desktop zoom reset to 100%." if result is not None
                     else "Could not reset the desktop zoom (keyboard control unavailable).")
        return True
    if arg in ("", "in", "+", "up"):
        result = _zoom_set_percent(direction="in")
        send_message(chat_id, f"Desktop zoomed in to about {result}%." if result is not None
                     else "Could not zoom in (keyboard control unavailable).")
        return True
    if arg in ("out", "-", "down"):
        result = _zoom_set_percent(direction="out")
        send_message(chat_id, f"Desktop zoomed out to about {result}%." if result is not None
                     else "Could not zoom out (keyboard control unavailable).")
        return True
    try:
        value = float(arg.rstrip("%"))
    except ValueError:
        send_message(chat_id, "Usage: `zoom in` / `zoom out` / `zoom 150` / `zoom reset`")
        return True
    result = _zoom_set_percent(percent=value)
    send_message(chat_id, f"Desktop zoom set to about {result}%." if result is not None
                 else "Could not change the desktop zoom (keyboard control unavailable).")
    return True


def livestream_status(chat_id):
    if not _remote_chat_allowed(chat_id):
        return True
    port_ok = _is_port_open(5000)
    proc_ok = livestream_proc is not None and livestream_proc.poll() is None
    url = livestream_url
    # "Tunnel alive" only means cloudflared is running; the link itself can
    # still be unreachable from the internet, so probe it like a phone would.
    if url:
        public = "reachable" if _tunnel_probe(url) else "NOT reachable right now"
    else:
        public = "connecting" if livestream_active else "stopped"
    send_message(chat_id,
        f"Screen sharing status:\n- Active: {livestream_active}\n"
        f"- Web server: {livestream_flask_started} (port 5000 open={port_ok})\n"
        f"- Tunnel process alive: {proc_ok}\n"
        f"- Public link from the internet: {public}\n"
        f"- Screen URL: {url or ('connecting' if livestream_active else 'stopped')}\n"
        f"- Screen: {SCREEN_W}x{SCREEN_H}\n\n"
        + phonefs_service.status_text(chat_id), parse_mode=None)
    return True


def _serialize_remote_operation(function):
    @functools.wraps(function)
    def serialized(*args, **kwargs):
        # Telegram commands and the browser's stop button can arrive together.
        # Serialize whole operations without holding the state lock while
        # joining a supervisor that needs that state lock for its cleanup.
        with remote_operation_lock:
            return function(*args, **kwargs)
    return serialized


@_serialize_remote_operation
def livestream_stop(chat_id=None, notify=True):
    global livestream_active, livestream_url, livestream_proc, livestream_tunnel_thread
    if chat_id is not None and not _remote_chat_allowed(chat_id):
        return False
    with livestream_lock:
        livestream_active = False
        if livestream_stop_event:
            livestream_stop_event.set()
        process, thread = livestream_proc, livestream_tunnel_thread
        livestream_url = None
    terminate_process_tree(process)
    if thread and thread is not threading.current_thread():
        thread.join(timeout=5)
    with livestream_lock:
        livestream_proc = None
        livestream_tunnel_thread = None
        # Keep the existing web server for reuse. Starting another Flask server
        # on port 5000 after stop/restart used to cause an address-in-use error.
    phonefs_service.stop(chat_id)
    if notify and chat_id is not None:
        send_message(chat_id, "Screen sharing and PhoneFS stopped; both public tunnels are closed.", parse_mode=None)
    return True


@_serialize_remote_operation
def livestream_restart(chat_id):
    if not _remote_chat_allowed(chat_id):
        return True
    send_message(chat_id, "Restarting screen sharing + PhoneFS; a new PhoneFS password will be generated.", parse_mode=None)
    livestream_stop(chat_id, notify=False)
    livestream(chat_id)
    return True


def shutdown_remote_access():
    livestream_stop(notify=False)
    if livestream_server:
        livestream_server.shutdown()
        livestream_server.server_close()


# ---------- Screen capture: frame + visible cursor ----------
#
# mss does not include the mouse pointer, so a viewer could not see where the
# next click would land. The pointer is drawn into the frame instead. That
# also means a "static" screen changes a little whenever the mouse moves,
# which is exactly the feedback a remote desktop is expected to give.

# A small arrow, in the spirit of the Windows pointer. Each line is a row:
# "X" is the outline, "F" the fill, "." transparent.
_CURSOR_ART = (
    "X...........",
    "XX..........",
    "XFFX........",
    "XFFX........",
    "XFFFX.......",
    "XFFFFX......",
    "XFFFFFX.....",
    "XFFFFFFX....",
    "XFFFFFFFX...",
    "XFFFFFFFFX..",
    "XFFFFFFFFFX.",
    "XFFFFFFFFFFX",
    "XFFFFFXXXXXX",
    "XFFXFFX.....",
    "XFX.XFFX....",
    "XX..XFFX....",
    "X....XFFX...",
    ".....XFFX...",
    "......XX....",
)
_CURSOR_PALETTE = {"X": (0, 0, 0), "F": (255, 255, 255)}


def _cursor_sprite():
    """('W', 'H', rows of (b, g, r) or None) built without numpy."""
    rows = _CURSOR_ART
    height = len(rows)
    width = max(len(row) for row in rows)
    pixels = []
    for row in rows:
        line = []
        for column in range(width):
            char = row[column] if column < len(row) else "."
            line.append(_CURSOR_PALETTE.get(char))
        pixels.append(line)
    return width, height, pixels


def draw_cursor(frame, x, y):
    """Draw the pointer into a BGR ``frame`` using numpy slicing.

    ``frame[y, x]`` is written as a channel tuple, so no numpy import is
    needed in this module (the runner only imports numpy inside the screen
    server, which is why the sprite is plain data).
    """
    if frame is None or x is None or y is None:
        return frame
    try:
        height, width = frame.shape[0], frame.shape[1]
        sprite_w, sprite_h, pixels = _cursor_sprite()
        left = max(0, min(width - sprite_w, int(x)))
        top = max(0, min(height - sprite_h, int(y)))
        for row in range(sprite_h):
            for column in range(sprite_w):
                colour = pixels[row][column]
                if colour is not None and top + row < height and left + column < width:
                    frame[top + row, left + column] = colour
    except Exception as exc:            # never break the stream for a cursor
        print(f"[cursor] {exc}")
    return frame


class ScreenCapture:
    """Grab the primary monitor as BGR, with the pointer drawn on top."""

    def __init__(self, mss_module, cv2_module, np_module):
        self.mss = mss_module
        self.cv2 = cv2_module
        self.np = np_module

    def size(self):
        with self.mss.mss() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            return monitor["width"], monitor["height"]

    def grab(self):
        try:
            with self.mss.mss() as sct:
                monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                shot = self.np.array(sct.grab(monitor))
            frame = shot[:, :, :3].copy()          # BGRA -> BGR
            try:
                pyautogui = _ensure_pyautogui()
                if pyautogui:
                    point = pyautogui.position()
                    draw_cursor(frame, getattr(point, "x", point[0]), getattr(point, "y", point[1]))
            except Exception:
                pass
            return frame
        except Exception as exc:
            print(f"[capture] {exc}")
            return None


def create_desktop_app():
    """Build the remote-desktop Flask app.

    Flask, numpy, cv2 and mss are imported here rather than at module
    import time, so the Telegram bot still starts (and the offline tests
    still run) on a machine without the screen-capture stack installed.
    """
    global SCREEN_W, SCREEN_H
    from flask import Flask, Response, request, jsonify
    import numpy as np
    import cv2
    import mss

    app = Flask(__name__)
    # suppress flask logs
    import logging
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)

    # detect screen size once
    try:
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            SCREEN_W = mon["width"]
            SCREEN_H = mon["height"]
    except Exception:
        pass


    def _clamp_stream_width(value, default=960):
        # A zoomed-in viewer asks for more pixels; never let a request
        # pick a size that would starve the CPU.
        try:
            width = int(float(value))
        except (TypeError, ValueError):
            return default
        return max(480, min(1920, width))

    # ---- dirty-tile streaming -------------------------------------
    # One capture thread feeds every viewer. Only changed tiles are encoded,
    # so an idle desktop costs a heartbeat every few seconds instead of a
    # full JPEG frame ten times a second.

    capture = ScreenCapture(mss, cv2, np)
    try:
        SCREEN_W, SCREEN_H = capture.size()
    except Exception:
        pass
    hub = screen_delta.ScreenHub(capture.grab, scale_to=960,
                                encoder=screen_delta.TileEncoder())
    hub.start()

    @app.route("/frames")
    def frames_route():
        """Long-poll: what changed since ``seq`` (0 = first paint)."""
        try:
            since = int(float(request.args.get("seq", 0) or 0))
        except (TypeError, ValueError):
            since = 0
        try:
            timeout = float(request.args.get("wait", 20) or 20)
        except (TypeError, ValueError):
            timeout = 20.0
        timeout = max(0.0, min(30.0, timeout))
        payload = hub.frames_since(since, timeout=timeout)
        return jsonify(payload), 200, {
            "Cache-Control": "no-store",
            "X-Screen-Width": str(SCREEN_W),
            "X-Screen-Height": str(SCREEN_H),
        }

    @app.route("/tile")
    def tile_route():
        """Encoded pixels for one rectangle of one update."""
        try:
            seq = int(request.args.get("s", 0))
            index = int(request.args.get("i", 0))
        except (TypeError, ValueError):
            return Response("bad tile", status=400, mimetype="text/plain")
        blob = hub.tile(seq, index)
        if not blob:
            return Response("expired", status=410, mimetype="text/plain")
        data, mime = blob
        return Response(data, mimetype=mime, headers={
            "Cache-Control": "public, max-age=120",
            "Content-Length": str(len(data)),
        })

    @app.route("/quality")
    def quality_route():
        """Change the resolution of the stream (HD / low data)."""
        width = _clamp_stream_width(request.args.get("w"), 960)
        applied = hub.set_scale(width)
        return jsonify({"ok": True, "width": applied})

    @app.route("/stats")
    def stats_route():
        return jsonify(hub.stats())

    @app.route("/stream")
    def stream():
        # Kept for old bookmarks: a small MJPEG preview, not the viewer.
        return Response(gen_frames(_clamp_stream_width(request.args.get("w"), 640), 45),
                        mimetype='multipart/x-mixed-replace; boundary=frame')


    def gen_frames(width=640, quality=45):
        width = _clamp_stream_width(width)
        quality = max(20, min(85, int(quality)))
        while True:
            try:
                frame = capture.grab()
                if frame is None:
                    time.sleep(0.5)
                    continue
                h, w = frame.shape[:2]
                new_w = min(width, w)
                new_h = int(h * (new_w / w))
                if new_w != w:
                    frame = cv2.resize(frame, (new_w, new_h))
                _, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                frame_bytes = buffer.tobytes()
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n'
                       b'Content-Length: ' + str(len(frame_bytes)).encode() + b'\r\n\r\n' +
                       frame_bytes + b'\r\n')
                time.sleep(0.2)
            except Exception as e:
                print(f"Frame gen error: {e}")
                time.sleep(0.5)

    @app.route("/")
    def index():
        # The viewer is its own file so touch handling stays readable.
        # Never cached: a phone must not keep an old script that turned
        # swipes into mouse drags (that selected text instead of
        # scrolling).
        try:
            page = _desktop_client_html()
        except FileNotFoundError:
            return Response("desktop_client.html is missing next to runner.py",
                            status=500, mimetype="text/plain")
        # Rendered at request time so the tunnel readiness probe can prove the
        # answer came from this screen server (and not from some other host
        # reusing the quick-tunnel hostname).
        page = page.replace("<!--GitHub-VM-Remote-Desktop-->",
                            "<!--GitHub-VM-Remote-Desktop " + str(time.time()) + "-->")
        return Response(page, mimetype="text/html", headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache", "Expires": "0",
        })

    @app.route("/snapshot")
    def snapshot():
        try:
            # One JPEG of the current desktop (used by the viewer's fallback
            # and by anything that wants a still image), not the delta stream.
            data, w, h = take_screenshot_bytes(quality=35,
                                               width=_clamp_stream_width(request.args.get("w"), 960))
            if data is None:
                return Response("Capture failed", status=500)
            return Response(data, mimetype='image/jpeg', headers={
                'Cache-Control': 'no-store, no-cache, must-revalidate',
                'Pragma': 'no-cache', 'Expires': '0'
            })
        except Exception as e:
            return Response(f"Error: {e}", status=500)

    @app.route("/info")
    def info():
        return jsonify({"width": SCREEN_W, "height": SCREEN_H})

    @app.route("/input", methods=["POST"])
    def input_route():
        try:
            data = request.get_json(force=True) or {}
            action = (data.get("action") or "").lower()
            pyautogui = _ensure_pyautogui()
            if not pyautogui:
                return jsonify({"ok": False, "error": "pyautogui missing"})
            # Helpers to convert ratio/absolute coords, clamped to the
            # screen. Unclamped ratios (x_ratio=99) or NaN/inf used to reach
            # pyautogui unchecked (or crash int()).
            def _finite(value):
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    return None
                return number if math.isfinite(number) else None

            def _ratio_coord(value, total):
                number = _finite(value)
                if number is None:
                    return None
                return max(0, min(total - 1, int(max(0.0, min(1.0, number)) * total)))

            def _absolute_coord(value, total):
                number = _finite(value)
                if number is None:
                    return None
                return max(0, min(total - 1, int(number)))

            def to_coords(d):
                # support both ratio and absolute
                if "x_ratio" in d and "y_ratio" in d:
                    x = _ratio_coord(d["x_ratio"], SCREEN_W)
                    y = _ratio_coord(d["y_ratio"], SCREEN_H)
                    return (x, y) if x is not None and y is not None else (None, None)
                elif "x" in d and "y" in d:
                    x = _absolute_coord(d["x"], SCREEN_W)
                    y = _absolute_coord(d["y"], SCREEN_H)
                    return (x, y) if x is not None and y is not None else (None, None)
                else:
                    return None, None
            if action == "click":
                x,y = to_coords(data)
                if x is not None:
                    pyautogui.click(x, y)
                else:
                    pyautogui.click()
                return jsonify({"ok": True})
            elif action == "rclick" or action == "rightclick":
                x,y = to_coords(data)
                if x is not None:
                    pyautogui.rightClick(x, y)
                else:
                    pyautogui.rightClick()
                return jsonify({"ok": True})
            elif action in ("dblclick", "doubleclick", "double_click"):
                x,y = to_coords(data)
                if x is not None:
                    pyautogui.doubleClick(x, y)
                else:
                    pyautogui.doubleClick()
                return jsonify({"ok": True})
            elif action == "move":
                x,y = to_coords(data)
                if x is not None:
                    pyautogui.moveTo(x,y)
                return jsonify({"ok": True})
            elif action == "drag":
                x,y = to_coords(data)
                x2 = data.get("x2_ratio")
                x2i = _ratio_coord(x2, SCREEN_W) if x2 is not None else None
                y2i = _ratio_coord(data.get("y2_ratio"), SCREEN_H) if data.get("y2_ratio") is not None else None
                if x is not None and x2i is not None and y2i is not None:
                    pyautogui.moveTo(x,y, duration=0.05)
                    pyautogui.dragTo(x2i, y2i, duration=0.4, button='left')
                elif "x2" in data and "y2" in data:
                    x2a = _absolute_coord(data["x2"], SCREEN_W)
                    y2a = _absolute_coord(data["y2"], SCREEN_H)
                    if x2a is not None and y2a is not None:
                        pyautogui.moveTo(x,y, duration=0.05)
                        pyautogui.dragTo(x2a, y2a, duration=0.4)
                return jsonify({"ok": True})
            elif action == "scroll":
                # Two forms:
                #   {"amount": n}  -> n wheel notches (Telegram, older UI)
                #   {"pixels": true, "dx": px, "dy": px}
                #                  -> a swipe, replayed as real wheel notches
                # A swipe must scroll like the wheel: no button is held
                # and the pointer is not dragged, so it can never select
                # text or move a window (that was the old bug).
                if data.get("pixels"):
                    # A swipe is a wheel gesture, not a pointer drag: the
                    # mouse must stay where the user left it. Moving it here
                    # (as the previous build did, so the wheel landed under
                    # the finger) made the pointer race up and down the screen
                    # during every swipe, which also changed what the wheel
                    # scrolled. The viewer now parks the pointer once, when
                    # the finger touches down (action "pointer").
                    _ensure_scroll_worker()
                    with _scroll_target_lock:
                        queued = _scroll_flinger.feed(
                            data.get("dx", 0), data.get("dy", 0),
                            scale=_safe_scale(data.get("scale", 1.0)),
                            reset=bool(data.get("reset")))
                    return jsonify({"ok": True, "queued": len(queued)})
                try:
                    amt = int(float(data.get("amount", 300)))
                except (TypeError, ValueError):
                    amt = 0
                if amt:
                    pyautogui.scroll(_legacy_scroll_units(amt))
                return jsonify({"ok": True})
            elif action == "pointer":
                # Park the pointer under the finger once per gesture (the
                # viewer sends this on touch-down). A wheel event is
                # delivered to the window under the pointer, so the pointer
                # has to be in the right place *before* the first notch --
                # but it must not follow the swipe afterwards.
                cx, cy = to_coords(data)
                if cx is None:
                    return jsonify({"ok": False, "error": "pointer needs x/y"})
                with _scroll_target_lock:
                    try:
                        pyautogui.moveTo(cx, cy, duration=0)
                    except Exception as exc:
                        print(f"[pointer] move {exc}")
                        return jsonify({"ok": False, "error": str(exc)})
                return jsonify({"ok": True, "at": [cx, cy]})
            elif action == "zoom":
                # Desktop zoom on the VM. Pinching is normally handled
                # locally by the browser; this is the explicit path.
                percent = data.get("percent")
                try:
                    percent = float(percent) if percent is not None else None
                except (TypeError, ValueError):
                    percent = None
                direction = (data.get("direction") or "").lower() or None
                result = _zoom_set_percent(percent=percent, direction=direction)
                return jsonify({"ok": result is not None, "percent": result})
            elif action == "type":
                text = data.get("text", "")
                if not isinstance(text, str):
                    text = str(text)
                if len(text) > MAX_INPUT_TEXT_CHARS:
                    return jsonify({"ok": False, "error": f"text too long (max {MAX_INPUT_TEXT_CHARS} chars)"})
                if text:
                    # use clipboard for long text via helper but here simple
                    if len(text) > 80 or any(ord(c)>127 for c in text):
                        try:
                            import pyperclip
                            pyperclip.copy(text)
                            pyautogui.hotkey('ctrl','v')
                        except Exception:
                            pyautogui.write(text, interval=0.005)
                    else:
                        pyautogui.write(text, interval=0.01)
                return jsonify({"ok": True})
            elif action == "key":
                keys = data.get("keys") or data.get("key") or ""
                if keys:
                    # single key press
                    k = keys.lower().strip()
                    # map arrow aliases
                    if k in ("arrowup", "up"): pyautogui.press("up")
                    elif k in ("arrowdown", "down"): pyautogui.press("down")
                    elif k in ("arrowleft", "left"): pyautogui.press("left")
                    elif k in ("arrowright", "right"): pyautogui.press("right")
                    else: pyautogui.press(k)
                return jsonify({"ok": True})
            elif action == "hotkey":
                keys = data.get("keys") or ""
                if keys:
                    parts = [p.strip().lower() for p in re.split(r'\+', keys) if p.strip()]
                    # normalize
                    mp = {"cmd":"win","super":"win","windows":"win","return":"enter","esc":"escape","del":"delete"}
                    parts = [mp.get(p,p) for p in parts]
                    pyautogui.hotkey(*parts)
                return jsonify({"ok": True})
            elif action == "press":
                keys = data.get("keys") or data.get("key") or ""
                if keys:
                    if "+" in keys:
                        parts = [p.strip() for p in keys.split("+")]
                        pyautogui.hotkey(*parts)
                    else:
                        pyautogui.press(keys)
                return jsonify({"ok": True})
            else:
                return jsonify({"ok": False, "error": f"unknown action {action}"})
        except Exception as e:
            print(f"input error {e}")
            return jsonify({"ok": False, "error": str(e)})

    @app.route("/stop-stream")
    def stop_stream():
        livestream_stop(notify=False)
        return Response("Screen sharing and PhoneFS stopped", mimetype='text/plain')

    return app


@_serialize_remote_operation
def livestream(chat_id):
    global livestream_url, livestream_active, livestream_stop_event
    if not _remote_chat_allowed(chat_id, claim=True):
        return
    # PhoneFS setup is asynchronous and must not delay the working desktop.
    # Repeating livestream retries a failed/stopped PhoneFS session without
    # replacing a healthy screen tunnel or creating duplicate listeners.
    phonefs_service.start(chat_id)
    with livestream_lock:
        if livestream_active:
            message = (f"Screen sharing already running: {livestream_url}" if livestream_url
                       else "Screen sharing is starting; wait for its link.")
            stop_event = None
        else:
            livestream_stop_event = threading.Event()
            stop_event = livestream_stop_event
            livestream_active = True
            livestream_url = None
            message = "Starting screen sharing on port 5000 alongside PhoneFS on its own port..."
        reuse_server = livestream_flask_started and livestream_server is not None
    send_message(chat_id, message, parse_mode=None)
    if stop_event is None:
        return
    if reuse_server:
        _start_desktop_tunnel(chat_id, stop_event)
        return

    def run_server():
        global livestream_active, livestream_flask_started, livestream_server
        try:
            from werkzeug.serving import make_server
            app = create_desktop_app()
            with livestream_lock:
                if stop_event.is_set() or stop_event is not livestream_stop_event:
                    return
                if livestream_server is None:
                    # Bind synchronously so a port collision is caught here,
                    # rather than failing silently inside Flask's daemon thread.
                    livestream_server = make_server("0.0.0.0", 5000, app, threaded=True)
                    threading.Thread(target=livestream_server.serve_forever,
                                     daemon=True, name="Screen web server").start()
                livestream_flask_started = True
            _start_desktop_tunnel(chat_id, stop_event)

        except (Exception, SystemExit) as e:
            # werkzeug can raise SystemExit on a bind failure.
            with livestream_lock:
                if stop_event.is_set() or stop_event is not livestream_stop_event:
                    return
                livestream_active = False
                livestream_flask_started = livestream_server is not None
                stop_event.set()
            send_message(chat_id, f"Screen sharing error: {e}. PhoneFS is independent; use livestream status.", parse_mode=None)
            print(f"livestream error {e}", flush=True)

    threading.Thread(target=run_server, daemon=True, name="Screen startup").start()

WELCOME = (
    "*🖥️ GitHub VM - Full Remote Control*\n\n"
    "*📸 Screen & Remote:*\n"
    "- `screen` - Screenshot\n"
    "- `livestream` / `live` - Start Remote Desktop + PhoneFS automatically\n"
    "  Sends two links, VM user ID and a generated PhoneFS password\n"
    "- `livestream status` - Both links, credentials & diagnostics\n"
    "- `livestream restart` - Restart both with a fresh PhoneFS password\n"
    "- `stop stream` - Close both public tunnels\n\n"
    "*⌨️ Write / Keyboard / Mouse (NEW - Full Control):*\n"
    "- `type <text>` - Type text into active window (fast via clipboard if needed)\n"
    "- `paste <text>` / `typepaste <text>` - Paste via clipboard (best for long/unicode)\n"
    "- `press <key>` / `key <key>` / `hotkey <combo>` - Press keys\n"
    "  e.g. `press enter`, `press ctrl+c`, `press alt+f4`, `press win+r`, `press f5`\n"
    "- `click <x> <y>` - Click at coordinates (e.g. `click 500 300`)\n"
    "- `click <name>` - Click UI control by name\n"
    "- `rclick 100 200` / `rightclick` - Right click\n"
    "- `doubleclick 100 200` / `dclick` - Double click\n"
    "- `move 800 500` - Move mouse\n"
    "- `drag 100 100 500 500` - Drag\n"
    "- `scroll up 500` / `scroll down 500` / `scroll 300`\n"
    "- `zoom in` / `zoom out` / `zoom 150` / `zoom reset` - Zoom the VM desktop\n"
    "- `pos` - Show mouse position & screen size\n\n"
    "*📁 Files:*\n"
    "- `pwd` / `ls [path]` / `cat <file>` / `get <file>` (send file)\n"
    "- `mkdir <dir>` / `rm <path>` / `mv <src> <dst>` / `cp <src> <dst>`\n"
    "- `write <file> <content>` - Write file\n"
    "- `append <file> <content>` - Append\n"
    "- `find <pattern> [path]` / `tree [path]` / `du [path]`\n"
    "- `zip <src> [dst]` / `unzip <zip> [dst]` / `wget <url> [file]`\n"
    "- `touch <file>` / `rmdir <dir>` / `edit <file>` (show file to overwrite with `write`)\n"
    "- `cd <path>` - Change directory\n"
    "- Send any file/photo to VM to upload\n\n"
    "*🪟 Windows & Apps:*\n"
    "- `apps` - List available apps\n"
    "- `windows` / `opened apps` - List open windows\n"
    "- `open <app>` - Open app (e.g. `open notepad`, `open chrome`)\n"
    "- `browser <url>` - Open URL\n"
    "- `focus <window>` - Focus window\n"
    "- `close <window>` - Close (Alt+F4)\n"
    "- `minimize` / `maximize`\n"
    "- `buttons` - List controls in active window\n\n"
    "*⚙️ System:*\n"
    "- `ps` - Processes\n"
    "- `kill <pid_or_name>` / `killall <name>`\n"
    "- `sysinfo` - CPU/RAM/Disk/OS\n"
    "- `env [var]` (secrets redacted) / `uptime` / `ip` / `whoami` / `date`\n"
    "- `clip get` / `clip set <text>` / `copyclip <text>` / `clearclip` - Clipboard\n\n"
    "*💻 Shell / Code:*\n"
    "- `/<shell command>` - Run shell (e.g. `/dir`, `/pip list`)\n"
    "- `cmd <command>` / `exec <command>` - Explicit shell\n"
    "- Any other text runs as Python\n"
    "- `terminate` - Kill running task\n\n"
    "*💡 Tips:*\n"
    "- Use `livestream` then open link for phone/PC remote desktop like TeamViewer\n"
    "- Inside livestream: tap to click, type in box, use keyboard buttons\n"
    "- Via chat: `type Hello World` writes anywhere, `press win+r` opens Run, `click 900 500` clicks\n"
)

def _handle_telegram_update(upd):
    """Handle one Telegram update (extracted from main loop).

    One bad update must not lose the rest of a fetched batch, so
    main() calls this per update inside its own try/except.
    """
    msg = upd.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    if not chat_id or (ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID):
        return
    # Once remote access is claimed, protect credentials from other
    # chats' shell/file commands too (even if chat_id was not set).
    if livestream_chat_id is not None and chat_id != livestream_chat_id:
        return

    # file uploads -> save to VM
    if "document" in msg:
        download_file(chat_id, msg["document"]["file_id"], msg["document"].get("file_name", "file"))
        return
    elif "photo" in msg:
        download_file(chat_id, msg["photo"][-1]["file_id"], f"photo_{int(time.time())}.jpg")
        return

    orig_text = (msg.get("text") or "").strip()
    if not orig_text:
        return
    text = orig_text.lower()

    # ----- Help -----
    if text in ("/start", "/help", "help", "?", "menu"):
        send_message(chat_id, WELCOME)
        return
    if text == "/stop":
        send_message(chat_id, "Stopping bot...")
        sys.exit(0)
    if text in ("screen", "screenshot", "ss", "capture", "screen hd", "screen low", "screencap"):
        take_screenshot(chat_id, mode=text)
        return
    if text in ("livestream status", "live status", "stream status", "livestream url", "live url", "tunnel status", "tunnel url"):
        livestream_status(chat_id)
        return
    if text in ("livestream restart", "live restart", "stream restart", "restart stream", "restart livestream", "tunnel restart") or text in ("livestream reconnect", "reconnect"):
        livestream_restart(chat_id)
        return
    if text in ("livestream", "live", "stream", "remote", "desktop", "vs"):
        livestream(chat_id)
        return
    if text in ("stop stream", "stop livestream", "stop live", "close stream"):
        livestream_stop(chat_id)
        return
    if text in ("terminate", "killtask", "stop task", "cancel"):
        if _terminate_current_process():
            send_message(chat_id, "Terminated running task.")
        else:
            send_message(chat_id, "No running task.")
        return

    # ----- Input: keyboard / mouse - prioritize these before file/system -----
    # type / paste
    if text.startswith("type ") or text.startswith("typepaste ") or text.startswith("paste ") or text.startswith("typefast "):
        # preserve case
        if text.startswith("typepaste "):
            do_type(chat_id, orig_text[10:].strip(), use_clipboard=True)
        elif text.startswith("paste "):
            do_type(chat_id, orig_text[6:].strip(), use_clipboard=True)
        elif text.startswith("typefast "):
            do_type(chat_id, orig_text[9:].strip(), use_clipboard=True)
        else: # type
            do_type(chat_id, orig_text[5:].strip(), use_clipboard=False)
        return
    if text.startswith("key ") or text.startswith("press ") or text.startswith("hotkey ") or text.startswith("keys ") or text.startswith("key:"):
        # extract after first space
        if text.startswith("key "):
            combo = orig_text[4:].strip()
        elif text.startswith("press "):
            combo = orig_text[6:].strip()
        elif text.startswith("hotkey "):
            combo = orig_text[7:].strip()
        elif text.startswith("keys "):
            combo = orig_text[5:].strip()
        else:
            combo = orig_text[4:].strip()
        do_key(chat_id, combo)
        return
    # hold / release for keys
    if text.startswith("hold ") or text.startswith("release "):
        # hold/release via pyautogui keyDown/keyUp
        is_hold = text.startswith("hold ")
        key = orig_text[5:].strip() if is_hold else orig_text[8:].strip()
        try:
            pyautogui = _ensure_pyautogui()
            if pyautogui:
                if is_hold:
                    pyautogui.keyDown(key)
                    send_message(chat_id, f"Holding `{key}`")
                else:
                    pyautogui.keyUp(key)
                    send_message(chat_id, f"Released `{key}`")
        except Exception as e:
            send_message(chat_id, f"hold/release error: {e}")
        return
    # clipboard
    if text in ("clip get", "clipboard", "clipboard get", "pasteclip", "clip"):
        do_clipboard(chat_id, "get")
        return
    if text.startswith("clip set ") or text.startswith("clipboard set ") or text.startswith("copyclip ") or text.startswith("copytext ") or text.startswith("setclip "):
        if text.startswith("clip set "):
            payload = orig_text[9:].strip()
        elif text.startswith("clipboard set "):
            payload = orig_text[14:].strip()
        elif text.startswith("copyclip "):
            payload = orig_text[9:].strip()
        elif text.startswith("copytext "):
            payload = orig_text[9:].strip()
        else: # setclip
            payload = orig_text[8:].strip()
        do_clipboard(chat_id, "set", payload)
        return
    if text in ("clearclip", "clip clear", "clipboard clear"):
        do_clipboard(chat_id, "clear")
        send_message(chat_id, "Clipboard cleared")
        return
    # stdin to running process
    if text.startswith("input ") or text.startswith("sendinput ") or text.startswith("stdin ") or text == "input" or text == "stdin":
        payload = orig_text.split(" ",1)[1] if " " in orig_text else ""
        payload = payload.replace("\\n", "\n")
        if not payload and text in ("input", "stdin"):
            send_message(chat_id, "Usage: `input <text>` - sends text to running process stdin (for interactive commands)")
            return
        running_process = _snapshot_current_process()
        if running_process and running_process.poll() is None:
            try:
                if running_process.stdin:
                    running_process.stdin.write(payload + "\n")
                    running_process.stdin.flush()
                    send_message(chat_id, f"Sent input to process ({len(payload)} chars)")
                else:
                    send_message(chat_id, "Process stdin not available")
            except Exception as e:
                send_message(chat_id, f"input error: {e}")
        else:
            send_message(chat_id, "No running interactive process. `input <text>` only works when a command is running that waits for input.")
        return
    # mouse commands
    if text in ("pos", "position", "where", "mousepos", "mouse pos", "whereami mouse"):
        do_mouse(chat_id, "pos", "")
        return
    if text.startswith("move ") or text.startswith("mousemove "):
        arg = orig_text.split(" ",1)[1] if " " in orig_text else ""
        # distinguish mouse move (coords) vs file move (file paths)
        # mouse move is exactly two integers like "500 300"
        tokens = arg.strip().split()
        is_coords = len(tokens)==2 and all(tok.lstrip('-').isdigit() for tok in tokens)
        if is_coords:
            do_mouse(chat_id, "move", arg)
            return
        # else fall through to file handler (mv/move for files)
        pass
    if text.startswith("click ") or text == "click":
        arg = orig_text[6:].strip() if len(orig_text) > 5 else ""
        # detect coords vs name
        # if arg is coords like "100 200" then mouse click, else UI automation
        # We delegate to do_mouse which handles both, but for UI names containing numbers it may mis-handled
        # Use heuristic: if arg contains only digits/spaces/comma and 2 numbers -> coords
        coords = re.findall(r'-?\d+', arg)
        if len(coords) >= 2 and re.match(r'^[\d\s,\.x]+$', arg):
            do_mouse(chat_id, "click", arg)
        elif arg:
            # try to see if it's clearly coords with maybe "x"? For safety try do_mouse and fallback to UI
            if len(coords)>=2:
                do_mouse(chat_id, "click", arg)
            else:
                ui_automation(chat_id, "click", arg)
        else:
            do_mouse(chat_id, "click", "")
        return
    if text.startswith("rclick") or text.startswith("rightclick") or text.startswith("right click"):
        # extract args after keyword
        arg_orig = ""
        if " " in orig_text:
            # find first space
            arg_orig = orig_text.split(" ",1)[1]
            # For "right click ..." need to handle "right click 100 200" -> orig_text after "right click "
            if text.startswith("right click"):
                arg_orig = orig_text[12:].strip()
            elif text.startswith("rightclick"):
                arg_orig = orig_text[11:].strip()
            elif text.startswith("rclick"):
                arg_orig = orig_text[7:].strip()
        do_mouse(chat_id, "rclick", arg_orig)
        return
    if text.startswith("double click ") or text.startswith("doubleclick ") or text.startswith("dclick ") or text.startswith("dblclick "):
        if text.startswith("double click "):
            arg = orig_text[13:].strip()
        elif text.startswith("doubleclick "):
            arg = orig_text[12:].strip()
        elif text.startswith("dclick "):
            arg = orig_text[7:].strip()
        else:
            arg = orig_text[9:].strip()
        do_mouse(chat_id, "doubleclick", arg)
        return
    if text.startswith("drag "):
        arg = orig_text[5:].strip()
        do_mouse(chat_id, "drag", arg)
        return
    if text.startswith("scroll ") or text.startswith("wheel ") or text == "scroll" or text == "wheel":
        arg = orig_text.split(" ",1)[1] if " " in orig_text else ""
        do_mouse(chat_id, "scroll", arg)
        return
    if text == "zoom" or text.startswith("zoom "):
        arg = orig_text.split(" ", 1)[1] if " " in orig_text else ""
        do_zoom(chat_id, arg)
        return
    if text in ("holdmouse", "mousedown", "mouseup", "releasemouse"):
        if text in ("holdmouse", "mousedown"):
            do_mouse(chat_id, "hold", "")
        else:
            do_mouse(chat_id, "release", "")
        return

    # ----- Window / Apps -----
    if text in ("buttons", "controls", "list buttons", "show buttons"):
        ui_automation(chat_id, "list_buttons")
        return
    if text == "opened apps" or text in ("apps", "list apps", "available apps") :
        if text == "apps" or text.startswith("list apps"):
            ui_automation(chat_id, "available_apps", "list")
        else:
            # opened apps - we try enhanced handler too
            if not handle_window_commands(chat_id, orig_text, text):
                ui_automation(chat_id, "opened_apps")
        return
    if text in ("windows", "winlist", "list windows"):
        handle_window_commands(chat_id, orig_text, text)
        return
    if text.startswith("open ") or text.startswith("start "):
        # check if it's file command open? Already handled file? but open app takes precedence
        # If argument looks like file path with \ or / and exists, maybe open file?
        # For now treat as app launch
        ui_automation(chat_id, "available_apps", orig_text[5:].strip() if text.startswith("open ") else orig_text[6:].strip())
        return
    if text.startswith("browser ") or text.startswith("openurl ") or text.startswith("open url "):
        handle_window_commands(chat_id, orig_text, text)
        return
    if text.startswith("focus ") or text.startswith("activate ") or text.startswith("switch "):
        handle_window_commands(chat_id, orig_text, text)
        return
    if text.startswith("close ") or text.startswith("killwindow "):
        handle_window_commands(chat_id, orig_text, text)
        return
    if text in ("minimize", "maximize", "min", "max") or text.startswith("minimize ") or text.startswith("maximize "):
        handle_window_commands(chat_id, orig_text, text)
        return

    # ----- File commands -----
    if handle_file_commands(chat_id, orig_text, text):
        return
    # ----- System commands -----
    if handle_system_commands(chat_id, orig_text, text):
        return

    # ----- Direct shell vs python -----
    # explicit shell prefixes
    explicit_shell = False
    explicit_python = False
    if text.startswith("cmd ") or text.startswith("exec ") or text.startswith("shell "):
        explicit_shell = True
        # strip prefix
        if text.startswith("cmd "):
            orig_text = orig_text[4:].strip()
        elif text.startswith("exec "):
            orig_text = orig_text[5:].strip()
        else:
            orig_text = orig_text[6:].strip()
    elif text.startswith("py ") or text.startswith("python "):
        explicit_python = True
        if text.startswith("py "):
            orig_text = orig_text[3:].strip()
        else:
            orig_text = orig_text[7:].strip()

    is_shell = False
    if explicit_shell:
        is_shell = True
    elif explicit_python:
        is_shell = False
    else:
        # auto-detect: starts with / or known shell starters
        shell_starters = ["pip ", "pip3 ", "npm ", "npx ", "git ", "python ", "py ", "node ", "yarn ", "cargo ", "dotnet ", "powershell", "pwsh ", "cmd ", "bash ", "sh ", "curl ", "wget ", "choco ", "winget ", "java ", "javac ", "go ", "rustc ", "docker ", "kubectl ", "terraform ", "aws ", "az ", "gcloud ", "ls ", "dir", "echo ", "cat ", "type ", "mkdir ", "rm ", "del ", "copy ", "move ", "cd ", "pwd", "whoami", "hostname", "set ", "ipconfig", "ifconfig", "netstat", "tasklist", "ps", "kill"]
        if text.startswith("/"):
            is_shell = True
            orig_text = orig_text[1:].strip()
        elif any(text.startswith(s) for s in shell_starters):
            is_shell = True
        else:
            # Check for shell-like patterns: contains "&&" or "|" or ">"
            # but default to python for safety as before
            is_shell = False

    run_command(chat_id, orig_text, is_python=not is_shell)


def main():
    if not TOKEN:
        print("No TELEGRAM_BOT_TOKEN", flush=True)
        sys.exit(1)

    try:
        r = requests.get(f"{BASE}/getUpdates", params={"offset": -1}, timeout=10).json()
        offset = r["result"][0]["update_id"] + 1 if r.get("result") else 0
    except Exception:
        offset = 0

    print(f"Bot polling started. Allowed chat: {ALLOWED_CHAT_ID or 'any'} | CWD: {os.getcwd()}", flush=True)

    while True:
        try:
            updates = requests.get(f"{BASE}/getUpdates", params={"offset": offset, "timeout": 30}, timeout=40).json().get("result", [])
        except Exception as e:
            print(f"Main loop error: {e}", flush=True)
            time.sleep(5)
            continue
        for upd in updates:
            try:
                update_id = upd.get("update_id") if isinstance(upd, dict) else None
                if isinstance(update_id, int):
                    offset = update_id + 1
                _handle_telegram_update(upd)
            except Exception as e:
                # Isolate failures per update: previously an escaping
                # handler aborted the whole batch (offset already past
                # the current update), silently dropping every later
                # command in that fetch.
                print(f"Update handler error: {e}", flush=True)


if __name__ == "__main__":
    # A normal /stop, Ctrl+C or termination also closes PhoneFS's child tunnel.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    finally:
        shutdown_remote_access()
