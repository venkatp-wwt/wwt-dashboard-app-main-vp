"""
companion.py — WWT Pipeline Companion Desktop App
==================================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-17

OVERVIEW
--------
A floating desktop WebView window (~480px wide) that sits alongside Outlook
and auto-loads deal cards from the Pipeline Dashboard whenever an email
containing an IR number is selected in Outlook.

This is a macOS-only companion tool that bridges Microsoft Outlook and the
Flask web dashboard using AppleScript for Outlook integration and pywebview
for the embedded browser window.

USAGE
-----
  # Start Flask first, then launch the companion:
  python3 app.py &
  python3 companion.py

REQUIREMENTS
------------
  pip3 install pywebview
  macOS only — uses AppleScript + AppKit (not available on Linux/Windows)

HOW IT WORKS
------------
  1. Opens a WebView window pinned to the right side of the screen, showing
     http://localhost:5050/funnel?companion=<IR_NUMBER>

  2. A background polling thread runs every POLL_SEC seconds and:
       a. Runs an AppleScript snippet to read the subject of the currently
          selected email in Microsoft Outlook.
       b. Parses the subject with IR_PATTERN (regex: R-\d{8}).
       c. If an IR number is found, navigates the WebView to the deal card.
       d. Falls back to clipboard monitoring if Outlook is not in focus.

  3. A manual search bar is displayed in the window when no IR is detected
     automatically, allowing the user to type or paste an IR number.

CONFIGURATION CONSTANTS
-----------------------
  FLASK_URL    — Base URL of the running Flask app (default: localhost:5050)
  POLL_SEC     — Outlook poll interval in seconds (default: 2)
  WIN_WIDTH    — Companion window width in pixels (default: 480)
  WIN_HEIGHT   — Companion window height (adjusted to screen height at runtime)
  IR_PATTERN   — Compiled regex for matching R-XXXXXXXX IR numbers

DEPENDENCIES
------------
  pywebview    — Embedded WebView window (pip install pywebview)
  AppKit       — macOS screen geometry and clipboard access (bundled on macOS)
  subprocess   — Runs AppleScript via osascript
  threading    — Background polling thread

NOTES
-----
  - Flask must be running before launching the companion; otherwise the
    WebView will show a connection error until the server is available.
  - The window is intentionally non-resizable to preserve the side-panel
    layout; modify WIN_WIDTH to adjust.
  - AppleScript access to Outlook requires "Automation" permission granted
    in macOS System Preferences → Security & Privacy → Privacy → Automation.

Run Flask first:  python3 app.py
Then launch:      python3 companion.py
"""

import threading
import subprocess
import re
import time
import sys
import os
import logging
import logging.handlers
import webview
import AppKit
from pathlib import Path

# ── Logging — WARNING+ to file, 1-day retention ──────────────────
_LOG_DIR  = Path(__file__).parent / "logs"
_LOG_DIR.mkdir(exist_ok=True)
_LOG_FILE = _LOG_DIR / "companion.log"

_handler = logging.handlers.TimedRotatingFileHandler(
    _LOG_FILE,
    when       = "midnight",   # rotate at midnight
    interval   = 1,
    backupCount = 1,           # keep today + yesterday only
    encoding   = "utf-8",
)
_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
))
_handler.setLevel(logging.WARNING)

# Console handler — INFO+ to stdout
_console = logging.StreamHandler(sys.stdout)
_console.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
_console.setLevel(logging.INFO)

log = logging.getLogger("companion")
log.setLevel(logging.DEBUG)
log.addHandler(_handler)
log.addHandler(_console)

# ── Config ───────────────────────────────────────────────────────
FLASK_URL    = "http://localhost:5050/funnel?companion="
POLL_SEC     = 2        # seconds between Outlook polls
WIN_WIDTH    = 480
WIN_HEIGHT   = 900      # will be adjusted to screen height at runtime
IR_PATTERN   = re.compile(r'R-\d{8}', re.IGNORECASE)

# ── State ────────────────────────────────────────────────────────
_current_ir  = None
_window      = None
_ready       = threading.Event()   # set when webview page has loaded


# ── AppleScript: get selected Outlook email subject ──────────────
_SCRIPT_MESSAGE_VIEWER = """\
tell application "Microsoft Outlook"
    try
        set mv to message viewer 1
        set sel to selected messages of mv
        if (count of sel) > 0 then
            return subject of item 1 of sel
        end if
    end try
    return ""
end tell
"""

_SCRIPT_SELECTED = """\
tell application "Microsoft Outlook"
    try
        set sel to selected objects
        if (count of sel) > 0 then
            return subject of item 1 of sel
        end if
    end try
    return ""
end tell
"""

_SCRIPT_OPEN_WINDOWS = """\
tell application "Microsoft Outlook"
    try
        set result to {}
        set msgWins to every window whose class is message window
        repeat with w in msgWins
            set result to result & {name of w}
        end repeat
        return result
    end try
    return {}
end tell
"""

_SCRIPT_ALL_WINDOWS = """\
tell application "Microsoft Outlook"
    set titles to {}
    repeat with w in windows
        set titles to titles & {name of w}
    end repeat
    return titles
end tell
"""

def _run_script(script: str) -> str:
    """Run an AppleScript and return stripped stdout, or '' on error."""
    try:
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip()
    except Exception:
        return ""


def _outlook_subject() -> str | None:
    """
    Try four methods to get the subject of the currently viewed Outlook email:
    1. message viewer 1 → selected messages  (reading-pane selection, new Outlook)
    2. selected objects                       (classic highlighted list item)
    3. message windows                        (email opened in its own window)
    4. All window titles scan                 (last-resort IR pattern match)
    """
    # Method 1 — reading-pane: selected messages of message viewer
    subj = _run_script(_SCRIPT_MESSAGE_VIEWER)
    if subj:
        return subj

    # Method 2 — classic selected objects
    subj = _run_script(_SCRIPT_SELECTED)
    if subj:
        return subj

    # Method 3 — dedicated message windows (double-clicked email)
    titles = _run_script(_SCRIPT_OPEN_WINDOWS)
    for title in titles.split(", "):
        title = title.strip()
        if title and IR_PATTERN.search(title):
            return title

    # Method 4 — all window titles (catches any remaining case with IR number)
    titles = _run_script(_SCRIPT_ALL_WINDOWS)
    for title in titles.split(", "):
        title = title.strip()
        if title and IR_PATTERN.search(title):
            return title

    return None


def _extract_ir(text: str | None) -> str | None:
    if not text:
        return None
    m = IR_PATTERN.search(text)
    return m.group(0).upper() if m else None


_pb = AppKit.NSPasteboard.generalPasteboard()


def _clipboard_ir() -> str | None:
    """
    Read the clipboard using NSPasteboard (no subprocess).
    Returns an IR string if the clipboard contains R-XXXXXXXX, else None.
    """
    try:
        text = _pb.stringForType_(AppKit.NSPasteboardTypeString)
        if text:
            return _extract_ir(str(text))
    except Exception:
        pass
    return None


# ── JS API — exposed to the webview via pywebview js_api ─────────
class CompanionAPI:
    """Methods callable from JavaScript as window.pywebview.api.*"""

    def get_clipboard_ir(self) -> str:
        """Return the IR number in the clipboard, or '' if none found.

        Called when the user clicks the green Refresh button in the companion
        window.  pywebview wraps the return value in a Promise on the JS side.
        """
        ir = _clipboard_ir()
        log.info("Clipboard check (manual): %s", ir or "none")
        return ir or ""


def _js(script: str):
    """Safely evaluate JS in the webview.

    pywebview raises 'string does not match expected' when a JS expression
    returns undefined/null/object instead of a primitive.  Appending '; null'
    forces a serialisable return value and avoids the error.
    """
    if not _window:
        return
    try:
        _window.evaluate_js(script + "; null")
    except Exception as e:
        # Non-fatal — JS bridge hiccup, keep polling
        log.warning("evaluate_js failed: %s", e)


def _load_ir(ir: str):
    """Tell the webview to open this deal — waits until page is ready."""
    global _current_ir
    if ir == _current_ir:
        return
    log.info("Loading deal: %s", ir)
    _current_ir = ir
    _js(f'openDealByIR("{ir}")')


def _clear_ir():
    """Close the deal card and return to idle search bar."""
    global _current_ir
    if _current_ir is None:
        return
    log.info("Clearing deal card")
    _current_ir = None
    _js(
        "var ov=document.getElementById('kd-overlay');"
        "if(ov) ov.style.display='none';"
    )


# ── Background polling thread ────────────────────────────────────
def _poll():
    """Poll Outlook every POLL_SEC seconds via AppleScript.

    Clipboard detection has been moved to a manual green Refresh button in the
    companion window — users click it when they want to load an IR from clipboard.
    """
    _ready.wait()           # don't poll until page has loaded
    time.sleep(0.5)         # give JS a moment to initialise
    log.info("Polling started (Outlook AppleScript only)")

    while True:
        try:
            subject = _outlook_subject()
            ir = _extract_ir(subject)
            if ir:
                log.info("IR detected via Outlook: %s", ir)
                _load_ir(ir)

        except Exception as e:
            log.error("Poll loop error: %s", e, exc_info=True)

        time.sleep(POLL_SEC)


# ── WebView callbacks ────────────────────────────────────────────
def _on_page_loaded():
    """Fired by window.events.loaded every time a page finishes loading."""
    global _current_ir
    log.info("Page loaded")
    if _window:
        _js("document.body.classList.add('companion-mode')")

        # Wait for page JS to finish initialising _allRows.
        time.sleep(1.2)

        # Check Outlook (in case an email is already open in its own window)
        ir = _extract_ir(_outlook_subject())
        # Fallback: seed from clipboard if it already holds an IR
        if not ir:
            ir = _clipboard_ir()
        if ir:
            _current_ir = None          # force reload even if same IR
            _js(f'openDealByIR("{ir}")')

    _ready.set()


# ── Screen geometry helper ───────────────────────────────────────
def _screen_width() -> int:
    try:
        r = subprocess.run(
            ["osascript", "-e",
             'tell application "Finder" to get bounds of window of desktop'],
            capture_output=True, text=True, timeout=3
        )
        parts = r.stdout.strip().split(", ")
        return int(parts[2]) if len(parts) == 4 else 1440
    except Exception:
        return 1440


# ── Entry point ──────────────────────────────────────────────────
def main():
    global _window

    sw = _screen_width()
    x  = sw - WIN_WIDTH - 4   # right side, small gap from edge

    _api = CompanionAPI()

    _window = webview.create_window(
        title      = "WWT Pipeline Companion",
        url        = FLASK_URL,
        width      = WIN_WIDTH,
        height     = WIN_HEIGHT,
        x          = x,
        y          = 0,
        resizable  = True,
        frameless  = False,
        easy_drag  = False,
        background_color = "#0D1B2A",
        js_api     = _api,
    )

    # Hook page-loaded event so companion-mode is applied on every navigation
    _window.events.loaded += _on_page_loaded

    # Start background poll thread
    t = threading.Thread(target=_poll, daemon=True)
    t.start()

    log.info("Companion window created (w=%d x=%d)", WIN_WIDTH, x)
    # Start webview — blocks until window is closed
    webview.start()
    log.info("Companion window closed")


if __name__ == "__main__":
    log.info("=== WWT Pipeline Companion starting — log: %s ===", _LOG_FILE)
    import urllib.request
    try:
        urllib.request.urlopen("http://localhost:5050/api/funnel", timeout=3)
    except Exception:
        log.error("Flask is not running on localhost:5050 — start app.py first")
        print("⚠️  Flask is not running. Start it first:  python3 app.py")
        sys.exit(1)

    main()
