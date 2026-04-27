"""
launcher.py — Tkinter Service Control Panel (Desktop GUI)
===========================================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
launcher.py is the desktop entry point for the WWT SC&E Dashboard. It renders
a lightweight Tkinter window that lets the user start, stop, and pause the
application's two backend services (Flask and the worker daemon) before
opening the web UI in a browser.

This is intentionally NOT the web server itself — it is a system-tray-style
control panel that manages the Flask and worker processes via service_manager.

USAGE
-----
  python3 launcher.py

WINDOW LAYOUT
-------------
  ┌─────────────────────────────────────────┐
  │  WWT Logo / Header bar (WWT Red)        │
  ├─────────────────────────────────────────┤
  │  [●] Flask Server      [Start] [Stop]   │
  │  [●] Worker Daemon     [Start] [Stop]   │
  ├─────────────────────────────────────────┤
  │  [  Open Dashboard  ]  [  Pause All  ]  │
  └─────────────────────────────────────────┘

  Status dot colors:
    Green  (#1E8C4E) — service is running
    Amber  (#C07A00) — service is starting or paused
    Gray   (#9AA5B1) — service is stopped

UI COMPONENTS
-------------
  ServiceRow       — Reusable row widget: status dot + label + action buttons.
                     One instance per managed service.

  _poll_status()   — Tkinter after() loop (every POLL_MS ms) that calls
                     service_manager.get_status() and refreshes the dots.

  _open_browser()  — Opens http://localhost:5050 in the default browser.
                     Only enabled when Flask is confirmed running.

BRAND COLORS (WWT)
------------------
  WWT_RED    = #C8102E   — Header background, primary accent
  WWT_NAVY   = #0D1B2A   — Text on dark backgrounds
  WWT_LIGHT  = #F4F6F8   — Window background
  WWT_BORDER = #DDE3EA   — Card borders

DEPENDENCIES
------------
  tkinter         — Standard library GUI (bundled with CPython on macOS/Linux)
  service_manager — Process control (local module)
  webbrowser      — Opens the dashboard URL in the default browser
"""

import tkinter as tk
from tkinter import ttk, messagebox
import threading
import webbrowser
import time
import sys
import os

# Ensure we can import from same directory
sys.path.insert(0, os.path.dirname(__file__))
import service_manager as sm

FLASK_URL   = f"http://localhost:{sm.FLASK_PORT}"
POLL_MS     = 2000       # status poll interval in ms
WWT_RED     = "#C8102E"
WWT_NAVY    = "#0D1B2A"
WWT_LIGHT   = "#F4F6F8"
WWT_BORDER  = "#DDE3EA"
WWT_WHITE   = "#FFFFFF"
GREEN       = "#1E8C4E"
AMBER       = "#C07A00"
GRAY        = "#9AA5B1"


class ServiceRow:
    """One row in the control panel: status dot, label, and action buttons."""

    def __init__(self, parent, row_idx: int, service_key: str, display_name: str,
                 start_fn, stop_fn, pause_fn=None):
        self.service_key  = service_key
        self.start_fn     = start_fn
        self.stop_fn      = stop_fn
        self.pause_fn     = pause_fn
        self._busy        = False

        # Status dot (canvas circle)
        self.canvas = tk.Canvas(parent, width=18, height=18,
                                bg=WWT_LIGHT, highlightthickness=0)
        self.canvas.grid(row=row_idx, column=0, padx=(16, 8), pady=10)
        self.dot = self.canvas.create_oval(3, 3, 15, 15, fill=GRAY, outline="")

        # Service name label
        tk.Label(parent, text=display_name, bg=WWT_LIGHT,
                 font=("Helvetica", 12, "bold"), fg=WWT_NAVY,
                 anchor="w").grid(row=row_idx, column=1, sticky="w", padx=4)

        # Status text
        self.status_var = tk.StringVar(value="Checking…")
        tk.Label(parent, textvariable=self.status_var, bg=WWT_LIGHT,
                 font=("Helvetica", 10), fg=GRAY, width=14,
                 anchor="w").grid(row=row_idx, column=2, padx=8)

        # Buttons
        btn_cfg = dict(font=("Helvetica", 10), relief="flat",
                       cursor="hand2", padx=10, pady=4)

        self.btn_start = tk.Button(parent, text="▶ Start",
                                   bg=GREEN, fg="white",
                                   command=self._start, **btn_cfg)
        self.btn_start.grid(row=row_idx, column=3, padx=4)

        self.btn_stop = tk.Button(parent, text="■ Stop",
                                  bg=WWT_RED, fg="white",
                                  command=self._stop, **btn_cfg)
        self.btn_stop.grid(row=row_idx, column=4, padx=4)

        if pause_fn:
            self.btn_pause = tk.Button(parent, text="⏸ Pause",
                                       bg=AMBER, fg="white",
                                       command=self._pause, **btn_cfg)
            self.btn_pause.grid(row=row_idx, column=5, padx=4)
        else:
            # DB has no pause (file-based); show a greyed placeholder
            tk.Label(parent, text="", bg=WWT_LIGHT, width=8).grid(row=row_idx, column=5, padx=4)

        # Log line
        self.log_var = tk.StringVar(value="")
        tk.Label(parent, textvariable=self.log_var, bg=WWT_LIGHT,
                 font=("Helvetica", 9), fg=GRAY, anchor="w"
                 ).grid(row=row_idx, column=6, sticky="w", padx=8)

    # ── Status update ──────────────────────────────────────── #

    def update_status(self, running: bool, paused: bool, pid=None):
        if running and paused:
            color, text = AMBER, "Paused"
            if hasattr(self, 'btn_pause'):
                self.btn_pause.config(text="▶ Resume", bg=GREEN)
        elif running:
            color, text = GREEN, f"Running{' (pid '+str(pid)+')' if pid else ''}"
            if hasattr(self, 'btn_pause'):
                self.btn_pause.config(text="⏸ Pause", bg=AMBER)
        else:
            color, text = GRAY, "Stopped"
            if hasattr(self, 'btn_pause'):
                self.btn_pause.config(text="⏸ Pause", bg=AMBER)

        self.canvas.itemconfig(self.dot, fill=color)
        self.status_var.set(text)
        self.btn_start.config(state="disabled" if running else "normal")
        self.btn_stop.config(state="normal" if running else "disabled")

    def _log(self, msg: str):
        self.log_var.set(msg[:60])

    # ── Button actions (run in thread to avoid UI freeze) ──── #

    def _run(self, fn, label):
        if self._busy:
            return
        self._busy = True
        self._log(f"{label}…")

        def task():
            result = fn()
            self._log(result.get("msg", ""))
            self._busy = False

        threading.Thread(target=task, daemon=True).start()

    def _start(self):  self._run(self.start_fn, "Starting")
    def _stop(self):   self._run(self.stop_fn,  "Stopping")
    def _pause(self):
        if self.pause_fn:
            self._run(self.pause_fn, "Toggling pause")


# ====================================================================
# Main Application Window
# ====================================================================

class LauncherApp(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("WWT SC&E Dashboard — Service Control")
        self.resizable(False, False)
        self.configure(bg=WWT_NAVY)

        self._build_ui()
        self._poll_status()

    # ── Build UI ─────────────────────────────────────────── #

    def _build_ui(self):
        # ── Header bar ──
        header = tk.Frame(self, bg=WWT_NAVY, pady=14)
        header.pack(fill="x")

        tk.Label(header, text=" WWT ", bg=WWT_RED, fg="white",
                 font=("Helvetica", 13, "bold"), padx=6, pady=2
                 ).pack(side="left", padx=(20, 10))

        tk.Label(header, text="SC&E Dashboard  ·  Service Control",
                 bg=WWT_NAVY, fg="white",
                 font=("Helvetica", 13, "bold")
                 ).pack(side="left")

        # ── Service rows ──
        panel = tk.Frame(self, bg=WWT_LIGHT, pady=8)
        panel.pack(fill="both", expand=True)

        # Column headers
        headers = ["", "Service", "Status", "Start", "Stop", "Pause/Resume", "Log"]
        for i, h in enumerate(headers):
            tk.Label(panel, text=h, bg=WWT_LIGHT,
                     font=("Helvetica", 9, "bold"), fg=GRAY,
                     anchor="w"
                     ).grid(row=0, column=i, padx=(16 if i == 0 else 4), sticky="w")

        # Thin separator
        sep = tk.Frame(panel, bg=WWT_BORDER, height=1)
        sep.grid(row=1, column=0, columnspan=7, sticky="ew", padx=16, pady=4)

        # Service rows
        self.row_web = ServiceRow(
            panel, 2, "web", "Web Server (Flask)",
            sm.start_web, sm.stop_web, sm.pause_web,
        )
        self.row_db = ServiceRow(
            panel, 3, "db", "Database (SQLite)",
            lambda: {"ok": True, "msg": "SQLite is file-based — always on"},
            lambda: {"ok": False, "msg": "SQLite cannot be stopped separately"},
            None,
        )
        self.row_worker = ServiceRow(
            panel, 4, "worker", "Background Worker",
            sm.start_worker, sm.stop_worker, sm.pause_worker,
        )

        # ── Divider ──
        tk.Frame(panel, bg=WWT_BORDER, height=1
                 ).grid(row=5, column=0, columnspan=7, sticky="ew", padx=16, pady=8)

        # ── Bottom action strip ──
        action_row = tk.Frame(panel, bg=WWT_LIGHT)
        action_row.grid(row=6, column=0, columnspan=7, sticky="ew", padx=16, pady=(0, 14))

        btn_cfg = dict(font=("Helvetica", 11, "bold"), relief="flat",
                       cursor="hand2", padx=16, pady=7)

        tk.Button(action_row, text="▶▶  Start All Services",
                  bg=GREEN, fg="white",
                  command=self._start_all, **btn_cfg
                  ).pack(side="left", padx=(0, 10))

        tk.Button(action_row, text="■■  Stop All Services",
                  bg=WWT_RED, fg="white",
                  command=self._stop_all, **btn_cfg
                  ).pack(side="left", padx=(0, 10))

        self.btn_browser = tk.Button(action_row, text="🌐  Open Dashboard",
                                     bg=WWT_NAVY, fg="white",
                                     command=self._open_browser, **btn_cfg)
        self.btn_browser.pack(side="left", padx=(0, 10))

        tk.Button(action_row, text="✕  Quit",
                  bg="#3A3A3A", fg="white",
                  command=self._quit, **btn_cfg
                  ).pack(side="right")

        # ── Status footer ──
        self.footer_var = tk.StringVar(value="Ready")
        tk.Label(self, textvariable=self.footer_var,
                 bg=WWT_NAVY, fg=GRAY,
                 font=("Helvetica", 9), anchor="w", padx=16, pady=6
                 ).pack(fill="x")

    # ── Status Polling ────────────────────────────────────── #

    def _poll_status(self):
        try:
            status = sm.get_status()
            web    = status["web"]
            db_s   = status["db"]
            wk     = status["worker"]

            self.row_web.update_status(web["running"],    web["paused"],    web["pid"])
            self.row_db.update_status(db_s["running"],   db_s["paused"],   None)
            self.row_worker.update_status(wk["running"], wk["paused"],     wk["pid"])

            web_ok = web["running"] and not web["paused"]
            self.btn_browser.config(
                state="normal" if web_ok else "disabled",
                bg=WWT_NAVY if web_ok else "#555"
            )

            parts = []
            if web["running"]:    parts.append("Web ✓")
            if db_s["running"]:   parts.append("DB ✓")
            if wk["running"]:     parts.append("Worker ✓")
            self.footer_var.set("Services: " + "  ·  ".join(parts) if parts else "All services stopped")

        except Exception as e:
            self.footer_var.set(f"Status error: {e}")

        self.after(POLL_MS, self._poll_status)

    # ── Bulk Actions ──────────────────────────────────────── #

    def _start_all(self):
        def task():
            results = sm.start_all()
            msgs = [f"{name}: {r['msg']}" for name, r in results]
            self.footer_var.set("  |  ".join(msgs)[:120])
        threading.Thread(target=task, daemon=True).start()

    def _stop_all(self):
        if not messagebox.askyesno("Stop All", "Stop all running services?"):
            return
        def task():
            results = sm.stop_all()
            msgs = [f"{name}: {r['msg']}" for name, r in results]
            self.footer_var.set("  |  ".join(msgs)[:120])
        threading.Thread(target=task, daemon=True).start()

    def _open_browser(self):
        webbrowser.open(FLASK_URL)

    def _quit(self):
        status = sm.get_status()
        running = [k for k, v in status.items() if v["running"]]
        if running:
            confirm = messagebox.askyesno(
                "Quit",
                f"Services still running: {', '.join(running)}\nStop them and quit?"
            )
            if not confirm:
                return
            sm.stop_all()
        self.destroy()


# ====================================================================
# Entry point
# ====================================================================

if __name__ == "__main__":
    app = LauncherApp()
    # Center on screen
    app.update_idletasks()
    w, h = app.winfo_width(), app.winfo_height()
    sw   = app.winfo_screenwidth()
    sh   = app.winfo_screenheight()
    app.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")
    app.mainloop()
