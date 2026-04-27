# WWT SC&E Dashboard

**Internal pipeline and service management tool for Avinash Gautam, Solutions Architect — World Wide Technology SC&E**

---

## What It Does

A locally-hosted Flask web application that centralises WWT SC&E deal management in one place:

- **Pipeline Funnel** — Track every opportunity from Intake through Closed-Won across all WWT workflow stages
- **AI Content Generation** — Claude-powered drafting of IR comments, Notables, and AE emails
- **Service Catalog** — Browse and search the WWT Master Service Catalog
- **Admin Tools** — User management and bulk data updates

---

## Architecture

```
launcher.py          ← Desktop GUI (Tkinter) — start/stop services
    │
    ├── app.py       ← Flask web server  →  http://localhost:5050
    ├── db.py        ← SQLite data layer  →  data/dashboard.db
    ├── worker.py    ← Background daemon (health checks, log rotation)
    └── service_manager.py  ← Process lifecycle (PID tracking, signals)

import_catalog.py   ← One-time ETL: loads WWT Master Service Catalog
```

---

## Quick Start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Create your .env file (copy from .env.example)
cp .env.example .env
# → Fill in ANTHROPIC_API_KEY and DASHBOARD credentials

# 3. Launch the control panel
python3 launcher.py
# → Click "Start" for Flask and Worker, then "Open Dashboard"
```

Or run headless (no GUI):

```bash
python3 app.py        # Flask only
python3 worker.py     # Worker only
```

---

## Environment Variables

Create a `.env` file in the project root (never commit this file):

```ini
# Anthropic Claude — required for AI generation features
ANTHROPIC_API_KEY=sk-ant-...

# Dashboard login credentials
DASHBOARD_USER=admin
DASHBOARD_PASS=your-password-here

# Flask session secret (use a long random string in production)
DASHBOARD_SECRET=change-me-to-something-random
```

---

## Project Structure

```
DASHBOARD-APP/
├── app.py                  # Flask routes and API endpoints
├── db.py                   # Database schema, migrations, helpers
├── worker.py               # Background job daemon
├── service_manager.py      # Process start/stop/status
├── launcher.py             # Tkinter desktop control panel
├── import_catalog.py       # ETL: import WWT Master Service Catalog
├── requirements.txt        # Python dependencies
├── data/                   # Runtime data (gitignored)
│   ├── dashboard.db        # SQLite database
│   ├── web.log             # Flask access/error log
│   └── worker.log          # Worker daemon log
├── static/
│   ├── css/style.css       # Application styles
│   └── js/main.js          # Frontend JavaScript
└── templates/              # Jinja2 HTML templates
    ├── base.html
    ├── funnel.html         # Main pipeline dashboard
    ├── service_catalog.html
    ├── solution_progress.html
    └── ...
```

---

## Service Catalog Import

To load or refresh the WWT Master Service Catalog:

```bash
python3 import_catalog.py /path/to/Master_Service_Catalog_Offerings.xlsx
```

This replaces all existing catalog rows with the latest official data.

---

## Version History

| Version | Date       | Notes                          |
|---------|------------|--------------------------------|
| 1.0.0   | 2026-04-15 | Initial release — full pipeline + catalog + AI generation |

---

*Internal tool — World Wide Technology SC&E | Not for distribution*
