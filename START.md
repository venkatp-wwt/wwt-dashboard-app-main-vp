# WWT SC&E Dashboard — Start Guide

## First-time setup

```bash
cd DASHBOARD-APP

# 1. Install dependencies
pip3 install flask anthropic openpyxl pandas

# 2. Initialize the database (creates data/dashboard.db with demo data)
python3 -c "import db; db.init_db()"

# 3. (Optional) Load real WWT Master Service Catalog
python3 import_catalog.py
```

## Start the app

### Option A — Desktop launcher (recommended)
```bash
python3 launcher.py
```
Opens a control panel to Start / Stop / Pause the web server and background worker.
Click **Open Dashboard** to open the browser.

### Option B — Run Flask directly
```bash
FLASK_APP=app.py python3 -m flask run --port 5050
```
Then open: http://localhost:5050

## Enable Ask Claude (optional)

Set your Anthropic API key before starting:
```bash
export ANTHROPIC_API_KEY=sk-ant-...
python3 launcher.py
```
Without the key, the Ask Claude button shows a warning instead of calling Claude.

## Dashboard views

| View | URL | Data source |
|---|---|---|
| Home | / | Pipeline summary |
| Funnel | /funnel | funnel_opportunities table |
| Solution Progress | /solution-progress | funnel_opportunities by workflow stage |
| Service Catalog | /service-catalog | service_catalog + roles + EMEA rates |
| Productized Services | /productized-services | productized_services table |
| Admin Users | /admin-users | admin_users table |

## File layout

```
DASHBOARD-APP/
├── app.py              Flask web application
├── db.py               Database schema, migrations, seed data
├── launcher.py         Tkinter desktop control panel
├── service_manager.py  Process start/stop/pause helpers
├── worker.py           Background task daemon
├── import_catalog.py   One-time real catalog data import
├── data/
│   └── dashboard.db    SQLite database (auto-created)
├── static/css/
│   └── style.css       WWT-branded styles
└── templates/          Jinja2 HTML templates
```

## Demo data

The database seeds with 14 representative deals covering all pipeline stages:
- Intake (3 deals) — MBTA, LADWP, Stl CC
- Proposal (3 deals) — NYC Parks, Metro Transit, Port Authority
- SoW Draft (4 deals) — JFK T6, Chicago CTA, Illinois, SEPTA
- Negotiation (2 deals) — DoD SLED, PANYNJ
- Won / Lost (1 each)

Total demo pipeline: ~$3.3M revenue across 14 opportunities.
