"""
worker.py — Background Worker Daemon
======================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
This module runs as a long-lived background process separate from the Flask
web server. It is responsible for periodic maintenance tasks that should not
block HTTP request handling.

PROCESS LIFECYCLE
-----------------
  Start : service_manager.py launches this via subprocess.Popen()
  Stop  : service_manager.py sends SIGTERM → _handle_term() sets _running=False
           → main loop exits cleanly after finishing the current sleep cycle
  PID   : Stored in data/services.json by service_manager.py for tracking

SCHEDULED JOBS (run on configurable intervals)
----------------------------------------------
  _check_db_health()   — Verifies dashboard.db is accessible and not locked.
                          Logs a WARNING if the WAL file grows unexpectedly.

  _rotate_logs()       — Truncates web.log and worker.log if they exceed
                          MAX_LOG_BYTES (default 10 MB) to prevent disk fill.

  _refresh_cache()     — Placeholder for any in-memory cache invalidation
                          (e.g., service catalog lookups). Currently a no-op.

JOB SCHEDULE
------------
  All jobs run in sequence every POLL_INTERVAL seconds (default: 60).
  The loop uses time.sleep() rather than APScheduler to keep dependencies
  minimal — the worker process is intentionally lightweight.

LOGGING
-------
  Writes to data/worker.log (rotating by size, not by date).
  Also echoes to stdout so service_manager can capture output if needed.
  Log format: YYYY-MM-DD HH:MM:SS [WORKER] LEVEL message

SIGNAL HANDLING
---------------
  SIGTERM → graceful shutdown (finishes current iteration then exits)
  SIGKILL → immediate termination (OS-level, no cleanup)

DEPENDENCIES
------------
  Standard library only — no third-party packages required.
"""

import time
import logging
import os
import signal
import sys
from pathlib import Path
from datetime import datetime

BASE_DIR = Path(__file__).parent
LOG_FILE = BASE_DIR / "data" / "worker.log"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [WORKER] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("worker")

_running = True


def _handle_term(signum, frame):
    global _running
    log.info("Received SIGTERM — shutting down worker gracefully.")
    _running = False


signal.signal(signal.SIGTERM, _handle_term)


# ------------------------------------------------------------------ #
# Jobs                                                                 #
# ------------------------------------------------------------------ #

def job_db_heartbeat():
    """Verify the SQLite database is accessible."""
    try:
        import db
        result = db.query("SELECT COUNT(*) as cnt FROM funnel_opportunities")
        log.info(f"DB heartbeat OK — {result[0]['cnt']} funnel opportunities")
    except Exception as e:
        log.error(f"DB heartbeat FAILED: {e}")


def job_stale_ir_check():
    """Flag funnel opportunities that haven't been updated in 14+ days."""
    try:
        import db
        rows = db.query("""
            SELECT ir_number, opportunity, stage, updated_at
            FROM funnel_opportunities
            WHERE julianday('now') - julianday(updated_at) > 14
              AND stage NOT IN ('Won','Lost')
        """)
        if rows:
            log.warning(f"Stale IRs ({len(rows)}): {[r['ir_number'] for r in rows]}")
        else:
            log.info("Stale IR check: no stale records found")
    except Exception as e:
        log.error(f"Stale IR check failed: {e}")


def job_log_rotation():
    """Rotate log files over 5 MB."""
    for log_name in ("web.log", "worker.log"):
        path = BASE_DIR / "data" / log_name
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            backup = path.with_suffix(f".{datetime.now().strftime('%Y%m%d%H%M%S')}.log")
            path.rename(backup)
            log.info(f"Rotated {log_name} → {backup.name}")


def job_summary_stats():
    """Log a quick pipeline summary to the worker log."""
    try:
        import db
        stages = db.query("""
            SELECT stage, COUNT(*) as cnt, ROUND(SUM(value_usd)/1000,1) as total_k
            FROM funnel_opportunities
            GROUP BY stage
            ORDER BY CASE stage
                WHEN 'Intake' THEN 1 WHEN 'Qualification' THEN 2
                WHEN 'Proposal' THEN 3 WHEN 'SoW Draft' THEN 4
                WHEN 'Negotiation' THEN 5 WHEN 'Won' THEN 6
                ELSE 7 END
        """)
        summary = " | ".join(f"{r['stage']}: {r['cnt']} (${r['total_k']}k)" for r in stages)
        log.info(f"Pipeline summary — {summary}")
    except Exception as e:
        log.error(f"Summary stats failed: {e}")


# ------------------------------------------------------------------ #
# Main loop                                                            #
# ------------------------------------------------------------------ #

SCHEDULE = [
    # (interval_seconds, job_function)
    (60,   job_db_heartbeat),
    (300,  job_stale_ir_check),
    (600,  job_summary_stats),
    (3600, job_log_rotation),
]

_last_run = {fn.__name__: 0 for _, fn in SCHEDULE}


def main():
    log.info("Worker daemon started (PID %d)", os.getpid())

    # Run all jobs once on startup
    for _, fn in SCHEDULE:
        try:
            fn()
            _last_run[fn.__name__] = time.time()
        except Exception as e:
            log.error(f"Startup job {fn.__name__} failed: {e}")

    while _running:
        now = time.time()
        for interval, fn in SCHEDULE:
            if now - _last_run.get(fn.__name__, 0) >= interval:
                try:
                    fn()
                    _last_run[fn.__name__] = now
                except Exception as e:
                    log.error(f"Job {fn.__name__} failed: {e}")
        time.sleep(5)

    log.info("Worker daemon stopped.")


if __name__ == "__main__":
    main()
