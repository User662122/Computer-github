# telegram-code-runner

Telegram-controlled GitHub Actions Windows VM — now with **full remote desktop** like TeamViewer, directly from Telegram + browser.

## Quick Start

1. Create the bot token: in Telegram, message **@BotFather**, send `/newbot`, choose a name and username, and copy the token it replies with. Add it as the repo secret `TELEGRAM_BOT_TOKEN` in repo Settings → Secrets → Actions. Never commit the token.
2. Find your numeric chat ID (recommended, see the note below): send any message (e.g. `/start`) to your new bot, then open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser and read `result[].message.chat.id` — that number (group chats are negative) is your `ALLOWED_CHAT_ID`. Paste **only the number** wherever the workflow asks for it; an `@username` is not accepted.
3. Run workflow **Telegram Runner** via Actions → Run workflow (optionally set Allowed Chat ID)
3. In Telegram, send `/start` to your bot → get full help
4. Send `livestream` → screen sharing **and PhoneFS** start automatically. Telegram receives both public links, the VM username/user ID, and a newly generated PhoneFS password. No ZIP download, BAT setup, or password copying on the VM is needed.

> Set an authorized chat ID when starting the workflow, or save it as the optional repository secret `ALLOWED_CHAT_ID`. The workflow input takes priority. If neither is set, the first chat to start remote access owns it for the rest of that run; other chats are ignored after that. Setting the ID in advance is safer, since shell/file commands are otherwise unrestricted before remote access is claimed.

## Automatic PhoneFS alongside screen sharing

Sending `livestream` (or `live`) starts **two separate listeners and two separate Cloudflare quick tunnels**:

| Service | Local port | Telegram reply |
|---|---|---|
| Interactive screen sharing | `5000` | Screen-sharing `https://…trycloudflare.com` link |
| PhoneFS file manager / command API | `8877`, or the next free port | Its own `https://…trycloudflare.com` link, VM user ID, generated password |

**Login note:** the linked PhoneFS build has **password-only authentication**. The user ID in the reply is the Windows VM account name (usually `runneradmin`), not a separate PhoneFS login account. Open the **PhoneFS URL** and enter the generated password; a username is not required.

- `livestream status` — show both service states, links, and the current PhoneFS credentials again, only to the owning chat.
- `livestream restart` — stop both tunnels and start them again with a fresh PhoneFS password. The screen web server is reused to avoid port conflicts.
- `stop stream` — close both public tunnels and stop PhoneFS and its child `cloudflared` process.
- Repeating `livestream` reuses running services. If PhoneFS failed or was stopped from its browser UI, it starts a fresh PhoneFS session without interrupting a working screen tunnel.
- PhoneFS setup runs in the background. A PhoneFS error is reported in Telegram and does not stop screen sharing. Startup failures are retried, including HTTP/2 fallback if QUIC is blocked.
- **The screen link is verified before it is sent.** cloudflared prints a quick-tunnel hostname before Cloudflare can route to it, which used to leave the chat with a link that opened a `502` or a stuck page. The runner now fetches the public URL itself, waits until it really serves this viewer (a marker rendered by the screen server), and only then sends it. If it never answers, a fresh tunnel is opened instead of a dead link.
- **A link that dies later is replaced automatically.** Once online, the public link is re-checked every ~45 s; after four failed checks in a row the tunnel is replaced, and the chat gets the new link. `livestream status` shows `Public link from the internet: reachable / NOT reachable right now`, which separates "cloudflared is running" from "the phone can actually open it". Each launch failure is reported the first three times per session (and always logged), so a failing loop no longer floods the chat.
- Quick tunnels can still take a few seconds to become reachable; the viewer reconnects by itself, and a refresh always helps. Both links are temporary and disappear when the workflow ends (maximum six hours).

The workflow pre-downloads the exact fixed Windows package from its public [Google Drive link](https://drive.google.com/file/d/11ZqoB5wQ0C0Ajj8MMCydDnD3OC_GEGKS/view?usp=drivesdk) (file id `11ZqoB5wQ0C0Ajj8MMCydDnD3OC_GEGKS`); the old GitHub copy was removed, so the download no longer uses `raw.githubusercontent.com`. The shared file is the generated single-file agent itself (`phonefs_win_FIXED.py`, produced by `make_bundle.py`); a ZIP containing that same agent is still accepted too. `.github/phonefs_service.py` verifies the package's SHA-256, uses **`phonefs_win_FIXED.py`** directly (never the setup BAT, which expects a different filename and can fall back to an older download), and confirms a bare script really is the agent before installing it. The download follows Google Drive's one-time confirmation page for large/scanned files (a second Drive host is tried as a mirror). Downloads and per-session config live under the runner's temporary directory, not in Git. PhoneFS needs no extra Python dependencies; it reuses the workflow's Python and `cloudflared`.

Passwords are generated with `secrets`, configured over stdin (not command-line arguments), and checked with an actual local login before Telegram receives the link. PhoneFS stores a password hash; the bot keeps the plaintext only in memory and does not log it. Neither public tunnel URL is printed in Actions logs. Each new session has its own config, so a saved password cannot silently replace the one sent to Telegram. The ZIP's hard-coded public Filebin URL announcement is disabled; Telegram is the announcement channel. The POSIX-only interactive PTY is disabled on this Windows build; its file manager and `/api/exec`, `/api/python`, and job APIs remain available.

**Security:** PhoneFS gives full file/command access to anyone with its URL and password. The screen-sharing link itself grants desktop control. Keep **both links and credentials private**, use a private authorized Telegram chat, and send `stop stream` when finished. `/stop` also cleans up both services when exiting the bot.

## Features

### 🖥️ Full VM Control (NEW — write anywhere, like local)
- **Type anywhere:** `type Hello World` — types into active window (Notepad, browser, etc).  
  Aliases: `paste <text>`, `typepaste <text>` for long/unicode via clipboard (reliable).
- **Keys & hotkeys:** `press enter`, `press ctrl+c`, `press alt+f4`, `press win+r`, `hotkey ctrl+shift+t`
- **Mouse:** `click 500 300` (coords), `click Save` (UI control name), `rclick 100 200`, `doubleclick 400 500`, `move 800 500`, `drag 100 100 500 500`, `scroll up 500`, `pos`
- **Live Remote Desktop:** `livestream` / `live` → get `https://*.trycloudflare.com` link.  
  Open on phone/PC: **tap to click, drag to select, scroll, type** in the text box, keyboard shortkeys (Ctrl+C/V, Alt+F4, Win+R…). Works like VNC with ~5-8 FPS, auto-reconnects.

#### Touch gestures (phone / tablet)

| Gesture | What it does |
|---|---|
| **One-finger swipe** | Scrolls the VM screen exactly like the mouse wheel (never moves the mouse) |
| **Two-finger pinch out / in** | Zooms the view in / out around your fingers |
| **Two-finger drag** | Pans the zoomed view |
| **Tap** | Left click at that point |
| **Long press** (~0.6 s) | Right click |
| **Double tap** | Double click |
| Mouse: wheel | Scroll, `Ctrl` + wheel | Zoom, middle-drag / `Alt` + drag | Pan |

The **Swipe: Scroll / Pan** toolbar button switches the one-finger gesture between scrolling the VM and panning a zoomed view (handy when the desktop is zoomed in). **🔍− / 🔍+ / Fit / 1:1** set the zoom without pinching, and the **HD** button (Auto/High/Low) decides how much screen resolution the live picture uses — Auto asks for more pixels while you are zoomed in and less when you are zoomed out.

A swipe is translated by the server into real wheel notches (with a carried remainder, so slow and fast swipes move the same distance), which is why it can no longer select text or drag a window. A wheel message goes to the window under the mouse, so the pointer is **parked under your finger once, when the touch starts**, and never moves again during that gesture — a previous build moved it on every scroll request, which made the pointer visibly race up and down the screen while swiping. One finger pixel is one *desktop* pixel (the picture is smaller than the desktop), so a swipe scrolls as far as the finger travels. Pinch zoom happens in the browser, so it stays instant; use `zoom in` / `zoom out` / `zoom 150` / `zoom reset` if you want the VM's own desktop zoom changed instead.

#### Bandwidth: only what changed is sent

The picture is **not** a stream of full JPEG frames any more (that re-sent the whole screen several times a second even when nothing moved — several Mbit/s of mobile data for a static desktop). It now works like VNC / TeamViewer / RDP:

* the desktop is cut into 32 px tiles and compared with the previous frame, so **only changed tiles are encoded**;
* neighbouring changed tiles are merged into a few small rectangles (typing costs ~1–3 KB instead of a whole frame);
* WebP is used when the installed OpenCV supports it (~30% smaller than JPEG for screen content), JPEG otherwise;
* the browser long-polls `/frames?seq=N` and downloads only the rectangles from `/tile`, drawing them on a canvas it keeps locally;
* a static screen therefore transfers **nothing** (a tiny heartbeat every 5 s keeps the poll alive), and a reconnecting phone resumes from the last full frame instead of starting over;
* the mouse pointer is drawn into the frame, so you can see where a click will land;
* **Data: Normal / Saver** in the toolbar drops to one tiny check about once a second after a few quiet seconds instead of holding a 20-second long-poll (handy on mobile data); touching the screen wakes it within about a second. The header/fps chip shows tiles drawn and KB received, and `/stats` reports the server side.

Resolution still follows the zoom level (Auto): it is capped at 960 px wide by default, up to 1600 while zoomed in, because a zoomed-in view needs real pixels more than an idle view does.

#### Try the gestures without a VM

```sh
python -m pip install -r requirements-dev.txt
python tools/preview_desktop.py --port 8000
```

This serves the real viewer against a drawn fake desktop, so swiping, pinching, tapping and wheel scrolling can be tried in a browser before running the workflow.

```sh
node tools/simulate_swipe.js          # what a phone swipe actually sends
```

That drives the real `desktop_client.html` script in Node with a fake DOM and a virtual clock, reproduces a 240 px one-finger swipe on a 390x780 phone view, and prints every request the viewer made: it must be exactly **one** pointer park (on touch-down, no `x_ratio` on the wheel requests afterwards), the wheel sum must equal the finger travel (factor 1.000), and no click/drag may be produced. The script asserts all of this — it exits non-zero when a check fails — and CI runs it on every push/PR.

### 📁 File Manager (Telegram)
- `pwd`, `ls [path]`, `cat <file>`, `get <file>` (sends file), `mkdir`, `rm`, `mv <src> <dst>`, `cp <src> <dst>`, `write <file> <text>`, `append <file> <text>`, `find <pattern>`, `tree`, `du`, `zip`, `unzip`, `wget <url>`, `cd <path>`
- **Upload:** just send any file/photo to Telegram → saved to VM (`/home/runner/...`)

### 🪟 Window & Apps
- `apps` (list start-menu & desktop), `windows` / `opened apps`, `open notepad` / `open chrome`, `browser https://...`, `focus <window>`, `close <window>` (Alt+F4), `minimize`/`maximize`, `buttons` (list controls in active window), `click <control name>`

### ⚙️ System
- `ps` (top processes), `kill <pid|name>`, `sysinfo` (CPU/RAM/Disk), `env [var]`, `uptime`, `ip`
- Clipboard: `clip get`, `clip set <text>`, `copyclip <text>`
- Interactive stdin: `input <text>` sends to running process (for prompts)
- `input`, `hold <key>` / `release <key>`

### 💻 Shell & Code
- `/<command>` → shell (e.g. `/dir`, `/pip list`), `cmd <command>` / `exec <command>` explicit shell
- Any other text → Python (runs as script)
- `terminate` kills running task

## Examples

```
screen
livestream
type Hello from my phone!
press win+r
type notepad
press enter
type This was typed remotely!
press ctrl+s
click 500 400
pos
ls
get myfile.zip
write notes.txt Hello\nWorld
browser https://google.com
sysinfo
```

## How it works

- GitHub Actions `windows-latest` runner checks out code, installs Python deps (`mss`, `opencv`, `flask`, `pyautogui`, `uiautomation`, `psutil`, `pyperclip`), installs `cloudflared`, then runs `.github/runner.py`.
- Runner polls Telegram `getUpdates`, executes commands, replies, serves Flask on `0.0.0.0:5000` for screen streaming, exposes via its own `cloudflared` tunnel. On `livestream`, it also launches the verified PhoneFS agent on a separate loopback port with an independent tunnel and sends the generated credentials to the owning chat.
- Mouse/keyboard injected via `pyautogui` + `uiautomation`; typing uses clipboard fallback for reliability on Unicode/long text.

## Workflow

`.github/workflows/telegram-runner.yml` installs dependencies, runs the offline regression tests, prepares the fixed PhoneFS agent, and starts `runner.py`. A failed pre-download is retried when you send `livestream`, rather than preventing the bot from starting. Timeout 360 min (6h) per run; re-run workflow to extend.

### Tests

```sh
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
ruff check .
node tools/simulate_swipe.js
```

`requirements-dev.txt` matters: `requests` alone is not enough (`runner.py` imports it at startup, and the screen-delta tests need NumPy/OpenCV — without OpenCV those 21 tests skip instead of running). The runtime workflow installs the pinned `requirements.txt` on Windows with Python 3.12, the same version CI uses. Nothing here needs a Telegram token, a real desktop, or a tunnel; the Windows-only helpers (`pyautogui`, `uiautomation`, `mss`) are stubbed or mocked.

### Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Actions run dies immediately with `ALLOWED_CHAT_ID must be a numeric...` | You pasted a username or text with spaces. Use only the numeric `chat.id` from `getUpdates` (step 2 above). |
| `No TELEGRAM_BOT_TOKEN` and the run exits | The secret is missing or misnamed. It must be exactly `TELEGRAM_BOT_TOKEN` under Settings → Secrets → Actions. |
| Bot never replies | Check you messaged the right bot username, and (if `ALLOWED_CHAT_ID` is set) that the chat ID matches — other chats are silently ignored. |
| Screen link shows 502 / stuck page on first open | Wait a few seconds and refresh; the runner verifies the public link before sending it and replaces it automatically if it stops answering (`livestream status` shows reachability). |
| PhoneFS fails but screen sharing works | They are independent on purpose: send `livestream` again to retry PhoneFS, and check the run log for the pinned-package checksum message. |
| cloudflared checksum mismatch in the workflow log | The pinned download changed unexpectedly; do not bypass the check — update the pinned version/hash in `.github/workflows/telegram-runner.yml` after verifying the new release. |


The tests do not need a Telegram token or a public tunnel. They cover the pinned installer, checksum rejection, port fallback, private credential delivery, startup login verification, idempotent starts, fresh passwords on restart, stop/cancellation cleanup, and Telegram command routing. They also pin the tunnel lifecycle: an announced link must have answered the public probe first (`HTTP 502`, a dropped connection or another app's answer all count as unreachable), an unreachable link is never announced, and a link that stops answering is replaced with a new one. `tests/test_desktop_gestures.py` additionally pins the viewer's gestures: a swipe must produce wheel events and never press a mouse button, pixel deltas must survive as wheel notches, pinch zoom must be client side, and the desktop `zoom` command must step through Ctrl+plus/minus. Run the updated workflow on Windows for the final live Telegram/Cloudflare check.

---

> Tip: Use `livestream` for the most **local-like** experience. Open the link, tap where you want to click, type in the toolbar box → instantly appears in VM. Combine with `type` / `press` via Telegram for quick actions without opening the browser.
