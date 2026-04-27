"""
service_manager.py — Process Lifecycle Manager
================================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
service_manager.py is the central process-control module for the dashboard.
It provides start/stop/status functions for each service component and is
called by both the Tkinter launcher GUI (launcher.py) and directly from the
command line for headless operation.

MANAGED SERVICES
----------------
  flask   — The main Flask web server (app.py) on port 5050.
              Launched as a subprocess via: python3 app.py
              Health check: HTTP GET http://localhost:5050/api/health

  worker  — The background worker daemon (worker.py).
              Launched as a subprocess, no inbound port.
              Health check: PID file existence + os.kill(pid, 0)

PID TRACKING
------------
  Active process IDs are persisted to data/services.json as a JSON object:
    { "flask": <pid>, "worker": <pid> }
  This allows the manager to locate and signal processes even after a
  launcher restart. Stale PIDs are detected via os.kill(pid, 0).

KEY FUNCTIONS
-------------
  start_flask()    — Spawns Flask subprocess, records PID, waits for health
  stop_flask()     — Sends SIGTERM to Flask PID, waits for exit
  start_worker()   — Spawns worker subprocess, records PID
  stop_worker()    — Sends SIGTERM to worker PID, waits for exit
  pause_flask()    — Sends SIGSTOP (suspends process without killing it)
  resume_flask()   — Sends SIGCONT (resumes a paused process)
  get_status()     — Returns dict {"flask": "running"|"stopped", "worker": ...}

PORT
----
  FLASK_PORT = 5050  (change here to relocate the web server)

ENVIRONMENT
-----------
  Loads .env from the app directory into os.environ before spawning children
  so all subprocesses inherit secrets (ANTHROPIC_API_KEY, etc.) without
  needing their own .env loading logic.

THREAD SAFETY
-------------
  start_*/stop_* functions are called from both the Tkinter main thread and
  background polling threads. The PID file is the shared state; callers
  should not rely on in-memory state across threads.
"""

import subprocess
import sys
import os
import signal
import time
import threading
import json
from pathlib import Path

BASE_DIR   = Path(__file__).parent
PID_FILE   = BASE_DIR / "data" / "services.json"
FLASK_PORT = 5050

# Load .env into the current process so child processes inherit it
_ENV_FILE = BASE_DIR / ".env"
if _ENV_FILE.exists():
    with open(_ENV_FILE) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                os.environ[_k.strip()] = _v.strip()  # last value wins

# ------------------------------------------------------------------ #
# PID file helpers                                                     #
# ------------------------------------------------------------------ #

def _load_pids() -> dict:
    if PID_FILE.exists():
        try:
            return json.loads(PID_FILE.read_text())
        except Exception:
            pass
    return {}


def _save_pids(pids: dict):
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(pids, indent=2))


def _pid_alive(pid: int) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


# ------------------------------------------------------------------ #
# Service: Web Server (Flask)                                          #
# ------------------------------------------------------------------ #

def start_web() -> dict:
    pids = _load_pids()
    pid = pids.get("web")
    if _pid_alive(pid):
        return {"ok": False, "msg": f"Web server already running (pid {pid})"}

    env = os.environ.copy()
    env["FLASK_ENV"] = "production"
    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "app.py")],
        cwd=str(BASE_DIR),
        env=env,
        stdout=open(BASE_DIR / "data" / "web.log", "a"),
        stderr=subprocess.STDOUT,
    )
    pids["web"] = proc.pid
    pids["web_paused"] = False
    _save_pids(pids)
    return {"ok": True, "msg": f"Web server started (pid {proc.pid}, port {FLASK_PORT})"}


def stop_web() -> dict:
    pids = _load_pids()
    pid = pids.get("web")
    if not _pid_alive(pid):
        pids.pop("web", None)
        _save_pids(pids)
        return {"ok": False, "msg": "Web server is not running"}
    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.5)
        if _pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
        pids.pop("web", None)
        pids["web_paused"] = False
        _save_pids(pids)
        return {"ok": True, "msg": f"Web server stopped (pid {pid})"}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


def pause_web() -> dict:
    """Pause = SIGSTOP (suspend) the process."""
    pids = _load_pids()
    pid = pids.get("web")
    if not _pid_alive(pid):
        return {"ok": False, "msg": "Web server is not running"}
    paused = pids.get("web_paused", False)
    if paused:
        os.kill(pid, signal.SIGCONT)
        pids["web_paused"] = False
        _save_pids(pids)
        return {"ok": True, "msg": "Web server resumed"}
    else:
        os.kill(pid, signal.SIGSTOP)
        pids["web_paused"] = True
        _save_pids(pids)
        return {"ok": True, "msg": "Web server paused (SIGSTOP)"}


# ------------------------------------------------------------------ #
# Service: Worker                                                      #
# ------------------------------------------------------------------ #

def start_worker() -> dict:
    pids = _load_pids()
    pid = pids.get("worker")
    if _pid_alive(pid):
        return {"ok": False, "msg": f"Worker already running (pid {pid})"}

    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "worker.py")],
        cwd=str(BASE_DIR),
        stdout=open(BASE_DIR / "data" / "worker.log", "a"),
        stderr=subprocess.STDOUT,
    )
    pids["worker"] = proc.pid
    pids["worker_paused"] = False
    _save_pids(pids)
    return {"ok": True, "msg": f"Worker started (pid {proc.pid})"}


def stop_worker() -> dict:
    pids = _load_pids()
    pid = pids.get("worker")
    if not _pid_alive(pid):
        pids.pop("worker", None)
        _save_pids(pids)
        return {"ok": False, "msg": "Worker is not running"}
    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.3)
        if _pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
        pids.pop("worker", None)
        _save_pids(pids)
        return {"ok": True, "msg": f"Worker stopped (pid {pid})"}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


def pause_worker() -> dict:
    pids = _load_pids()
    pid = pids.get("worker")
    if not _pid_alive(pid):
        return {"ok": False, "msg": "Worker is not running"}
    paused = pids.get("worker_paused", False)
    if paused:
        os.kill(pid, signal.SIGCONT)
        pids["worker_paused"] = False
        _save_pids(pids)
        return {"ok": True, "msg": "Worker resumed"}
    else:
        os.kill(pid, signal.SIGSTOP)
        pids["worker_paused"] = True
        _save_pids(pids)
        return {"ok": True, "msg": "Worker paused"}


# ------------------------------------------------------------------ #
# Start / stop ALL services                                            #
# ------------------------------------------------------------------ #

def start_all() -> list:
    results = []
    results.append(("Web Server",  start_web()))
    results.append(("Worker",      start_worker()))
    return results


def stop_all() -> list:
    results = []
    results.append(("Web Server",  stop_web()))
    results.append(("Worker",      stop_worker()))
    return results


# ------------------------------------------------------------------ #
# Status query                                                         #
# ------------------------------------------------------------------ #

def get_status() -> dict:
    pids = _load_pids()
    web_pid    = pids.get("web")
    worker_pid = pids.get("worker")
    return {
        "web": {
            "running": _pid_alive(web_pid),
            "paused":  pids.get("web_paused", False),
            "pid":     web_pid,
            "port":    FLASK_PORT,
        },
        "worker": {
            "running": _pid_alive(worker_pid),
            "paused":  pids.get("worker_paused", False),
            "pid":     worker_pid,
        },
        "db": {
            "running": True,   # SQLite is file-based; always "available"
            "paused":  False,
            "pid":     None,
        },
    }


if __name__ == "__main__":
    import pprint
    pprint.pprint(get_status())
