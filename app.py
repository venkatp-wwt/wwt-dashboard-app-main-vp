"""
app.py — Flask Web Application (Main Entry Point)
==================================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
This is the primary Flask application for the WWT SC&E (Solution Consulting &
Engineering) Dashboard. It exposes a web UI on http://localhost:5050 and powers
all pipeline management, service catalog browsing, Claude-assisted content
generation, and administrative functions.

ARCHITECTURE
------------
  launcher.py          — Tkinter control panel (starts/stops this process)
  app.py   (this file) — Flask HTTP server + all route handlers
  db.py                — SQLite schema, migrations, and data-access helpers
  worker.py            — Background daemon (health checks, log rotation)
  service_manager.py   — Process lifecycle (start/stop/PID tracking)
  import_catalog.py    — One-time ETL: loads the WWT Master Service Catalog

ROUTE MAP (grouped by function)
--------------------------------
  Auth
    GET/POST  /login              — Username + secret-key authentication
    GET       /logout             — Clear session and redirect to login

  Dashboard
    GET       /                   — Main pipeline funnel view (funnel.html)
    GET       /api/opportunities  — JSON list of all active opportunities

  Opportunities (CRUD)
    POST      /api/opportunities                   — Create new opportunity
    PUT       /api/opportunities/<id>              — Full update
    PATCH     /api/opportunities/<id>/stage        — Stage-only update
    PATCH     /api/opportunities/<id>/sf_stage     — Salesforce stage update
    DELETE    /api/opportunities/<id>              — Soft-delete record

  Claude AI Content Generation
    POST      /api/generate/ir_comment             — Draft an IR comment
    POST      /api/generate/notable                — Draft a Notable entry
    POST      /api/generate/ae_email               — Draft an AE email

  Service Catalog
    GET       /catalog                             — Service catalog UI
    GET       /api/catalog                         — JSON catalog data

  Admin
    GET/POST  /admin/update                        — Bulk DB update tool
    GET       /admin/users                         — User management UI
    POST      /api/admin/users                     — Add/update user
    DELETE    /api/admin/users/<id>                — Remove user

DEPENDENCIES
------------
  flask         — HTTP framework and templating
  anthropic     — Claude Haiku for AI content generation
  db            — Local SQLite wrapper (see db.py)

ENVIRONMENT VARIABLES (from .env)
----------------------------------
  ANTHROPIC_API_KEY   — Required for Claude-assisted generation features
  DASHBOARD_SECRET    — Session secret key (fallback: "dev-secret")
  DASHBOARD_USER      — Default login username  (fallback: "admin")
  DASHBOARD_PASS      — Default login password  (fallback: "admin123")

NOTES
-----
  - The app loads .env from its own directory before importing anything else,
    so environment config is always available regardless of how the process
    is started (via launcher, CLI, or service_manager).
  - Claude features degrade gracefully if ANTHROPIC_API_KEY is missing or
    invalid — the UI hides AI buttons rather than raising errors.
  - All database operations are handled through db.py; app.py should not
    contain raw SQL.
"""

from flask import Flask, render_template, jsonify, request, abort, session, redirect, url_for, flash, send_from_directory
from functools import wraps
from datetime import date as _date_cls, datetime
import db
import json
import logging
import logging.handlers
import os
import secrets
import sys
from pathlib import Path

# ------------------------------------------------------------------ #
# Load .env from the app directory (if present)                        #
# ------------------------------------------------------------------ #
_ENV_FILE = Path(__file__).parent / ".env"
if _ENV_FILE.exists():
    with open(_ENV_FILE) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                os.environ[_k.strip()] = _v.strip()  # last value wins

# ------------------------------------------------------------------ #
# Claude / Anthropic                                                   #
# ------------------------------------------------------------------ #
try:
    import anthropic as _anthropic
    _api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    _is_placeholder = not _api_key or "your-key" in _api_key or "your-actual" in _api_key or len(_api_key) < 20
    _claude = _anthropic.Anthropic(api_key=_api_key, max_retries=3) if not _is_placeholder else None
    CLAUDE_AVAILABLE = bool(_claude)
except ImportError:
    _claude = None
    CLAUDE_AVAILABLE = False

CLAUDE_MODEL  = "claude-haiku-4-5-20251001"
CLAUDE_SYSTEM = """You are an expert WWT SC&E (Solution Consulting & Engineering) assistant \
for Avinash Gautam, Solutions Architect at World Wide Technology.

You help generate professional deal documentation: IR comments, Notables, and AE emails.
Follow these WWT SC&E standards:

IR COMMENTS — always include:
  [Date] — [SSA: Avinash Gautam]
  Status: [current workflow stage]
  Contract Vehicle: [confirmed or TBD — pending AE confirmation]
  Near/Offshore: [confirmed or TBD — pending AE confirmation]
  Next Steps: [bulleted list]
  [Any instructions for GSO / Legal / Contracts / Deals Review if applicable]

NOTABLES — brief milestone statements:
  Format: "[Milestone reached] — [Date]"
  Examples: "Requirements reviewed and locked — Apr 8, 2026"
             "SoW submitted to customer — Apr 8, 2026"
             "Deals Review completed — Apr 8, 2026"

AE EMAILS — professional, from Avinash Gautam to the AE:
  Subject: RE: [Opportunity Name] — SoW Attached / Financial Summary
  Include: deal overview, revenue, GP, GM%, SoW status, action items for AE.
  Tone: collaborative, concise, action-oriented.

Always use today's date (""" + __import__('datetime').date.today().isoformat() + """) unless told otherwise.
Never fabricate IR numbers, dollar amounts, or dates not present in the context.
If a field is unknown, note it as TBD."""

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "wwt-sce-dashboard-key-2026")

BASE_DIR = Path(__file__).parent

# ── File logging — WARNING+ with 1-day retention ───────────────── #
_LOG_DIR = BASE_DIR / "logs"
_LOG_DIR.mkdir(exist_ok=True)

_fh = logging.handlers.TimedRotatingFileHandler(
    _LOG_DIR / "app.log",
    when        = "midnight",
    interval    = 1,
    backupCount = 1,          # today + yesterday
    encoding    = "utf-8",
)
_fh.setLevel(logging.WARNING)
_fh.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
))

# Attach to root logger so Flask + Werkzeug warnings are captured
logging.getLogger().addHandler(_fh)
logging.getLogger().setLevel(logging.WARNING)

# Flask's own logger
app.logger.addHandler(_fh)
app.logger.setLevel(logging.WARNING)

# ── Power Automate Integration ─────────────────────────────────────── #
# Flow ID: f406f4dc-397b-f011-b4cc-7ced8d3c3a25  (Create Notable)
POWER_AUTOMATE_NOTABLE_URL = os.environ.get(
    "PA_NOTABLE_URL",
    "https://defaulta2d8e6b4e26e44218f3dec288c827c.7d.environment.api.powerplatform.com:443"
    "/powerautomate/automations/direct/workflows/02784838b2c44f07b0c0513b53564dac"
    "/triggers/manual/paths/invoke?api-version=1"
    "&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=n42P2jyCbA57SPi7iSm6lOroiH8xu1M7tNXhUPYXNCw"
)


# ------------------------------------------------------------------ #
# Authentication                                                       #
# ------------------------------------------------------------------ #
AUTH_USER = "gautama@wwt.com"
AUTH_KEY  = "a0LVs00000IAgJlMAL"
AUTH_PIN  = "7145"  # appended to YYMMDD

# Random token embedded in the funnel page for companion-mode fetch() calls.
# pywebview's WKWebView can't share session cookies with fetch(), so we use
# this header token instead of relying on the Flask session cookie.
COMPANION_TOKEN = secrets.token_urlsafe(32)

def _check_creds(email, access_key, secret):
    """Validate login: email + access key + YYMMDD7145 rolling secret."""
    today = _date_cls.today()
    valid_secrets = {
        today.strftime("%y%m%d") + AUTH_PIN,        # YYMMDD7145
        today.strftime("%Y%m%d") + AUTH_PIN,         # YYYYMMDD7145 (also accepted)
    }
    return (
        email.strip().lower() == AUTH_USER
        and access_key.strip() == AUTH_KEY
        and secret.strip() in valid_secrets
    )

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            # Companion page bypass (URL query param)
            if request.args.get("companion") is not None:
                return f(*args, **kwargs)
            # Companion fetch() bypass — pywebview can't share session cookies,
            # so the page embeds COMPANION_TOKEN and sends it as a header.
            if (COMPANION_TOKEN and
                    request.headers.get("X-Companion-Token") == COMPANION_TOKEN):
                return f(*args, **kwargs)
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return decorated


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email = request.form.get("email", "")
        access_key = request.form.get("access_key", "")
        secret = request.form.get("secret", "")
        print(f"[auth] Login attempt: email='{email.strip().lower()}' key_match={access_key.strip() == AUTH_KEY} secret_len={len(secret.strip())} expected_len={len(_date_cls.today().strftime('%y%m%d') + AUTH_PIN)}")
        if _check_creds(email, access_key, secret):
            session["authenticated"] = True
            session["user_email"] = email.strip().lower()
            next_url = request.args.get("next", "/")
            return redirect(next_url)
        else:
            error = "Invalid credentials. Secret format: YYMMDD + PIN"
    today_hint = _date_cls.today().strftime("%y%m%d") + "XXXX"
    return render_template("login.html", error=error, today_hint=today_hint)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ── Outlook Add-in Static Files ─────────────────────────────────
_ADDIN_DIR = os.path.join(os.path.dirname(__file__), "outlook-addin")

@app.route("/addin/")
@app.route("/addin/<path:filename>")
def addin_static(filename="taskpane.html"):
    """Serve the WWT Pipeline Outlook Add-in task pane and assets."""
    return send_from_directory(_ADDIN_DIR, filename)


@app.route("/companion")
def companion_app():
    """Pipeline Companion desktop app entry point."""
    ir = request.args.get("ir", "").strip().upper()
    return redirect("/funnel?companion=" + ir)


@app.before_request
def require_login():
    """Block all requests except login/logout/static/addin/companion if not authenticated."""
    allowed = ("login", "static", "addin_static")
    if request.endpoint and request.endpoint in allowed:
        return
    if request.path.startswith("/addin/") or request.path == "/addin":
        return
    if request.path.startswith("/api/"):
        return
    if request.path == "/companion" or request.path.startswith("/funnel") and request.args.get("companion") is not None:
        return
    if not session.get("authenticated"):
        return redirect(url_for("login", next=request.path))


# ------------------------------------------------------------------ #
# Template helpers                                                     #
# ------------------------------------------------------------------ #

@app.template_filter("format_number")
def format_number(value):
    """Format integer with thousands comma separator."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return value


@app.context_processor
def inject_now():
    from datetime import datetime
    return {"now": datetime.now().strftime("%b %d, %Y %H:%M")}


# ------------------------------------------------------------------ #
# Bootstrap DB on first run                                            #
# ------------------------------------------------------------------ #

with app.app_context():
    db.init_db()


# ================================================================== #
# HTML ROUTES                                                          #
# ================================================================== #

@app.route("/")
@login_required
def index():
    """Home — 4-tile dashboard launcher."""
    status = _pipeline_summary()
    return render_template("index.html", summary=status)


@app.route("/funnel")
@login_required
def funnel():
    """Funnel Dashboard Viewer."""
    stage_filter    = request.args.get("stage", "")
    sf_filter       = request.args.get("sf_stage", "")
    workflow_filter = request.args.get("workflow_stage", "")
    owner_filter    = request.args.get("owner", "")

    # Companion mode: exclude Won/Lost to keep payload small (~83 rows vs 292)
    # The companion only needs active pipeline deals for the deal card overlay
    is_companion = "companion" in request.args

    sql = """
        SELECT * FROM funnel_opportunities
        WHERE stage NOT IN ('Closed-Lost'{})
    """.format(", 'Won', 'Lost'" if is_companion else "")
    params = []
    if stage_filter:
        sql += " AND stage=?";           params.append(stage_filter)
    if sf_filter:
        sql += " AND sf_stage=?";        params.append(sf_filter)
    if workflow_filter:
        sql += " AND workflow_stage=?";  params.append(workflow_filter)
    if owner_filter:
        sql += " AND sa_owner=?";        params.append(owner_filter)

    sql += """
        ORDER BY CASE stage
            WHEN 'Intake' THEN 1 WHEN 'Qualification' THEN 2
            WHEN 'Proposal' THEN 3 WHEN 'SoW Draft' THEN 4
            WHEN 'Negotiation' THEN 5
            WHEN 'Won' THEN 6 WHEN 'Lost' THEN 7
            ELSE 8 END, close_date
    """
    rows = db.query(sql, params)

    by_stage = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(r)

    totals = db.query("""
        SELECT stage,
               COUNT(*) as cnt,
               ROUND(SUM(value_usd),0) as total,
               ROUND(SUM(gp),0)        as total_gp
        FROM funnel_opportunities
        GROUP BY stage
    """)

    # Advisory: flag deals with close_date this month not yet at Commit/Won
    from datetime import date
    this_month = date.today().strftime("%Y-%m")
    advisories = db.query("""
        SELECT opportunity_ref, ir_number, opportunity, account,
               sf_stage, close_date, stage
        FROM funnel_opportunities
        WHERE close_date LIKE ?
          AND stage NOT IN ('Won','Lost','Closed-Lost')
          AND sf_stage NOT IN ('Commit','Closed Won')
    """, (f"{this_month}%",))

    # Blockers count (any row with non-empty blockers, active deals)
    blockers = db.query("""
        SELECT opportunity_ref, ir_number, opportunity, account, blockers
        FROM funnel_opportunities
        WHERE blockers != ''
          AND blockers IS NOT NULL
          AND stage NOT IN ('Won','Lost','Closed-Lost')
    """)

    # Filter options
    owners          = db.query("SELECT DISTINCT sa_owner FROM funnel_opportunities ORDER BY sa_owner")
    workflow_stages = [{"workflow_stage": s} for s in db.WORKFLOW_STAGES]

    # Quarterly financial metrics — with Won and Backlog breakdowns
    quarterly = db.query("""
        SELECT
            CASE
                WHEN CAST(substr(close_date,6,2) AS INT) BETWEEN 1 AND 3 THEN 'Q1'
                WHEN CAST(substr(close_date,6,2) AS INT) BETWEEN 4 AND 6 THEN 'Q2'
                WHEN CAST(substr(close_date,6,2) AS INT) BETWEEN 7 AND 9 THEN 'Q3'
                WHEN CAST(substr(close_date,6,2) AS INT) BETWEEN 10 AND 12 THEN 'Q4'
                ELSE 'No Date'
            END as quarter,
            substr(close_date,1,4) as fiscal_year,

            -- Total (all deals in this quarter)
            COUNT(*) as deal_count,
            ROUND(SUM(value_usd),0) as total_revenue,
            ROUND(SUM(gp),0) as total_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as avg_gm,

            -- Won
            COUNT(CASE WHEN stage = 'Won' THEN 1 END) as won_count,
            ROUND(SUM(CASE WHEN stage = 'Won' THEN value_usd ELSE 0 END),0) as won_revenue,
            ROUND(SUM(CASE WHEN stage = 'Won' THEN gp ELSE 0 END),0) as won_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as won_gm,

            -- Backlog (active pipeline — not Won or Lost)
            COUNT(CASE WHEN stage NOT IN ('Won','Lost') THEN 1 END) as backlog_count,
            ROUND(SUM(CASE WHEN stage NOT IN ('Won','Lost') THEN value_usd ELSE 0 END),0) as backlog_revenue,
            ROUND(SUM(CASE WHEN stage NOT IN ('Won','Lost') THEN gp ELSE 0 END),0) as backlog_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as backlog_gm

        FROM funnel_opportunities
        WHERE close_date IS NOT NULL AND close_date != ''
        GROUP BY fiscal_year, quarter
        ORDER BY fiscal_year DESC, quarter
    """)

    # Sales P&L summary — group by sales_org with Won + Backlog breakdowns
    pnl_summary = db.query("""
        SELECT
            sales_org,
            -- Total
            COUNT(*) as deal_count,
            ROUND(SUM(value_usd),0) as total_revenue,
            ROUND(SUM(gp),0) as total_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as avg_gm,
            -- Won
            COUNT(CASE WHEN stage = 'Won' THEN 1 END) as won_count,
            ROUND(SUM(CASE WHEN stage = 'Won' THEN value_usd ELSE 0 END),0) as won_revenue,
            ROUND(SUM(CASE WHEN stage = 'Won' THEN gp ELSE 0 END),0) as won_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN stage = 'Won' AND value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as won_gm,
            -- Backlog (active — not Won or Lost)
            COUNT(CASE WHEN stage NOT IN ('Won','Lost') THEN 1 END) as backlog_count,
            ROUND(SUM(CASE WHEN stage NOT IN ('Won','Lost') THEN value_usd ELSE 0 END),0) as backlog_revenue,
            ROUND(SUM(CASE WHEN stage NOT IN ('Won','Lost') THEN gp ELSE 0 END),0) as backlog_gp,
            ROUND(
                CASE WHEN SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN value_usd END) > 0
                     THEN SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN gp END) * 100.0
                          / SUM(CASE WHEN stage NOT IN ('Won','Lost') AND value_usd > 0 THEN value_usd END)
                     ELSE NULL END, 1
            ) as backlog_gm
        FROM funnel_opportunities
        WHERE sales_org IS NOT NULL AND sales_org != ''
        GROUP BY sales_org
        ORDER BY SUM(value_usd) DESC
    """)

    import db as db_module
    from datetime import date as _date, timedelta as _td
    _today = _date.today().isoformat()
    _today_30 = (_date.today() + _td(days=30)).isoformat()

    backlog_counts = {}
    _bl_queries = {
        "stage-mismatch": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE sf_stage IN ('Closed Won','Closed-Not Won') AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
        "past-close": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE close_date < ? AND close_date IS NOT NULL AND stage NOT IN ('Won','Lost','Closed-Lost')", [_today]),
        "never-worked": ("""SELECT COUNT(*) as c FROM funnel_opportunities f
            WHERE f.stage NOT IN ('Won','Lost','Closed-Lost')
              AND f.ir_number IN (
                SELECT h.ir_number FROM opportunity_history h
                GROUP BY h.ir_number
                HAVING SUM(CASE WHEN h.source_skill != 'sf-reconcile' THEN 1 ELSE 0 END) = 0
              )""", []),
        "stage-regressed": ("""SELECT COUNT(DISTINCT f.ir_number) as c
            FROM funnel_opportunities f
            JOIN opportunity_history h ON f.ir_number = h.ir_number
            WHERE f.stage NOT IN ('Won','Lost','Closed-Lost')
              AND h.event_type = 'stage_change' AND h.title LIKE '%→ Intake'""", []),
        "has-blockers": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE blockers != '' AND blockers IS NOT NULL AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
        "out-of-process": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE out_of_process != '' AND out_of_process IS NOT NULL AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
        "aging-90": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE ir_created_date IS NOT NULL AND julianday('now') - julianday(ir_created_date) > 90 AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
        "missing-financials": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE (value_usd IS NULL OR value_usd = 0) AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
        "closing-30d": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE close_date BETWEEN ? AND ? AND stage NOT IN ('Won','Lost','Closed-Lost')", [_today, _today_30]),
        "no-close-date": ("SELECT COUNT(*) as c FROM funnel_opportunities WHERE (close_date IS NULL OR close_date = '') AND stage NOT IN ('Won','Lost','Closed-Lost')", []),
    }
    for k, (sql_bl, params_bl) in _bl_queries.items():
        r = db.query(sql_bl, params_bl)
        backlog_counts[k] = r[0]["c"] if r else 0

    # Split P&L records — Active = has backlog deals, Past = fully closed
    pnl_active = [p for p in pnl_summary if (p.get("backlog_count") or 0) > 0]
    pnl_past   = [p for p in pnl_summary if (p.get("backlog_count") or 0) == 0]

    # Split quarterly records into Past vs Active (current quarter + future)
    _q_order = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
    _now = _date.today()
    _cur_year = str(_now.year)
    _cur_q = "Q1" if _now.month <= 3 else "Q2" if _now.month <= 6 else "Q3" if _now.month <= 9 else "Q4"

    quarterly_past   = []
    quarterly_active = []
    for _q in quarterly:
        _fy = str(_q["fiscal_year"])
        _qt = _q["quarter"]
        if _fy < _cur_year:
            quarterly_past.append(_q)
        elif _fy == _cur_year and _q_order.get(_qt, 0) < _q_order.get(_cur_q, 0):
            quarterly_past.append(_q)
        else:
            quarterly_active.append(_q)

    return render_template(
        "funnel.html",
        rows=rows, by_stage=by_stage, totals=totals,
        advisories=advisories, blockers=blockers,
        owners=owners, workflow_stages=workflow_stages,
        pipeline_stages=db_module.PIPELINE_STAGES,
        sf_stages=db_module.SF_STAGES,
        sel_stage=stage_filter, sel_sf=sf_filter,
        sel_workflow=workflow_filter, sel_owner=owner_filter,
        today_month=_date.today().strftime("%Y-%m"),
        quarterly=quarterly,
        quarterly_past=quarterly_past,
        quarterly_active=quarterly_active,
        current_quarter=_cur_q,
        current_year=_cur_year,
        pnl_summary=pnl_summary,
        pnl_active=pnl_active,
        pnl_past=pnl_past,
        backlog_counts=backlog_counts,
        companion_token=COMPANION_TOKEN if is_companion else "",
    )



@app.route("/service-catalog")
@login_required
def service_catalog():
    """Service Catalog viewer — backed by real WWT catalog data."""
    area        = request.args.get("area", "")
    dtype       = request.args.get("delivery", "")
    cat_status  = request.args.get("cat_status", "Active")   # default Active only
    section     = request.args.get("section", "")
    expiry_soon = request.args.get("expiry_soon", "")         # flag: expiring within 90 days

    sql    = "SELECT * FROM service_catalog WHERE 1=1"
    params = []
    if area:
        sql += " AND solution_area=?";    params.append(area)
    if dtype:
        sql += " AND delivery_type=?";    params.append(dtype)
    if cat_status:
        sql += " AND catalog_status=?";   params.append(cat_status)
    if section:
        sql += " AND catalog_section=?";  params.append(section)
    if expiry_soon:
        sql += " AND expiry_date IS NOT NULL AND julianday(expiry_date) - julianday('now') <= 90"
    sql += " ORDER BY solution_area, service_name"

    rows = db.query(sql, params)

    # Attach delivery roles per item (keyed by catalog_id)
    all_roles = db.query(
        "SELECT * FROM service_catalog_roles ORDER BY catalog_id, role_number"
    )
    roles_by_id = {}
    for r in all_roles:
        roles_by_id.setdefault(r["catalog_id"], []).append(r)

    # Expiry summary for banner
    expiry_alerts = db.query("""
        SELECT catalog_id, service_name, solution_area, expiry_date, expiry_alert
        FROM service_catalog
        WHERE active=1
          AND expiry_date IS NOT NULL
          AND julianday(expiry_date) - julianday('now') <= 90
        ORDER BY expiry_date
    """)

    # Filter options
    areas    = db.query("SELECT DISTINCT solution_area  FROM service_catalog WHERE active=1 AND solution_area  IS NOT NULL ORDER BY solution_area")
    dtypes   = db.query("SELECT DISTINCT delivery_type  FROM service_catalog WHERE active=1 AND delivery_type  IS NOT NULL ORDER BY delivery_type")
    sections = db.query("SELECT DISTINCT catalog_section FROM service_catalog WHERE catalog_section IS NOT NULL ORDER BY catalog_section")
    statuses = db.query("SELECT DISTINCT catalog_status FROM service_catalog ORDER BY catalog_status")

    # Summary KPIs
    kpis = db.query("""
        SELECT
            SUM(CASE WHEN catalog_status='Active'      THEN 1 ELSE 0 END) as active_count,
            SUM(CASE WHEN catalog_status='Development' THEN 1 ELSE 0 END) as dev_count,
            SUM(CASE WHEN catalog_status='On Hold'     THEN 1 ELSE 0 END) as hold_count,
            SUM(CASE WHEN expiry_date IS NOT NULL
                      AND julianday(expiry_date) - julianday('now') <= 90
                      AND catalog_status='Active'
                     THEN 1 ELSE 0 END)                                   as expiring_soon,
            ROUND(MIN(CASE WHEN active=1 THEN list_price_usd END), 0)     as min_price,
            ROUND(MAX(CASE WHEN active=1 THEN list_price_usd END), 0)     as max_price
        FROM service_catalog
    """)[0]

    return render_template(
        "service_catalog.html",
        rows=rows, roles_by_id=roles_by_id,
        areas=areas, dtypes=dtypes, sections=sections, statuses=statuses,
        expiry_alerts=expiry_alerts, kpis=kpis,
        sel_area=area, sel_dtype=dtype, sel_status=cat_status,
        sel_section=section, sel_expiry=expiry_soon,
    )


@app.route("/api/service-catalog/<catalog_id>/emea")
def api_catalog_emea(catalog_id):
    """EMEA rate cards for a specific catalog item."""
    rows = db.query(
        "SELECT * FROM service_catalog_emea_rates WHERE catalog_id=? OR catalog_id LIKE ? ORDER BY catalog_id, country, currency",
        (catalog_id, catalog_id + "-%")
    )
    return jsonify(rows)


@app.route("/api/service-catalog/<catalog_id>/roles")
def api_catalog_roles(catalog_id):
    """Delivery roles for a specific catalog item."""
    rows = db.query(
        "SELECT * FROM service_catalog_roles WHERE catalog_id=? ORDER BY role_number",
        (catalog_id,)
    )
    return jsonify(rows)


@app.route("/admin-users")
@login_required
def admin_users():
    """Admin Users management page."""
    rows  = db.query("SELECT * FROM admin_users ORDER BY is_active DESC, last_name, first_name")
    stats = db.query("""
        SELECT
            SUM(is_active)       as active_count,
            SUM(1-is_active)     as revoked_count,
            COUNT(*)             as total_count
        FROM admin_users
    """)[0]
    return render_template("admin_users.html", rows=rows, stats=stats)


@app.route("/admin-update")
@login_required
def admin_update():
    """Admin Update page — file upload console for SF CSV, Catalog, and Productized Services."""
    return render_template("admin_update.html")


@app.route("/admin/upload/salesforce-csv", methods=["POST"])
@login_required
def upload_salesforce_csv():
    """Upload and upsert Salesforce AI Report CSV into funnel_opportunities."""
    import csv as _csv
    import io
    from datetime import datetime

    IR_STATUS_MAP = {
        "Closed - Won": "Won", "Closed Complete": "Won",
        "Closed - Not Qualified": "Lost", "Closed - Lost": "Lost",
        "Closed - Expired by System": "Lost", "Closed - Cancelled": "Lost",
        "Closed - No Bid": "Lost", "Closed - Support Not Needed": "Lost",
        "Closed - Wrong Team": "Lost", "Closed Incomplete": "Lost",
        "Rejected by Services Sales": "Lost", "Rejected by Solution Team": "Lost",
        "Closed": "Lost",
        "New": "Intake", "New - Approved by Solution Team": "Intake",
        "In Queue": "Intake", "SSA Assigned": "Intake", "SRC Analyst Working": "Intake",
        "Account Manager Working": "Qualification", "Active": "Qualification",
        "BD Working": "Qualification", "Services Team Working": "Qualification",
        "On Hold": "Qualification",
        "Closed - Submitted": "Proposal", "Deal Review Working": "Proposal",
        "Proposal Presented": "Proposal", "Submitted": "Proposal",
        "Under Legal Review": "Negotiation",
    }
    SF_STAGE_MAP = {
        "Closed Won": "Closed Won",
        "Closed Lost": "Closed-Not Won",
        "Closed:  No Bid": "Closed-Not Won",
    }

    f = request.files.get("file")
    if not f or not f.filename.endswith(".csv"):
        flash("Please upload a valid .csv file.", "error")
        return redirect(url_for("admin_update"))

    try:
        raw = f.read()
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                content = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            flash("Could not decode CSV — unsupported file encoding.", "error")
            return redirect(url_for("admin_update"))
        reader = _csv.DictReader(io.StringIO(content))
        rows   = list(reader)
        # Persist a copy so the daily sf-reconcile scheduled task can pick it up
        import os as _os
        _csv_save_path = _os.path.join(_os.path.dirname(__file__), "data", "latest_sf_report.csv")
        with open(_csv_save_path, "w", encoding="utf-8") as _fout:
            _fout.write(content)
    except Exception as e:
        flash(f"CSV parse error: {e}", "error")
        return redirect(url_for("admin_update"))

    inserted = 0
    updated  = 0
    skipped  = 0

    conn = db.get_connection()
    try:
        for row in rows:
            ir_number = (row.get("IR Number") or row.get("Request") or "").strip()
            if not ir_number:
                skipped += 1
                continue

            raw_status   = (row.get("IR Status") or row.get("Status") or "").strip()
            raw_sf_stage = (row.get("Stage") or "").strip()
            stage        = IR_STATUS_MAP.get(raw_status, "Qualification")
            sf_stage     = SF_STAGE_MAP.get(raw_sf_stage, raw_sf_stage) if raw_sf_stage else None

            raw_close = (row.get("Close Date") or row.get("Date Closed") or "").strip()
            try:
                close_date = datetime.strptime(raw_close, "%m/%d/%Y").strftime("%Y-%m-%d") if raw_close else None
            except ValueError:
                close_date = raw_close or None

            raw_created = (row.get("Created Date") or "").strip()
            try:
                ir_created_date = datetime.strptime(raw_created, "%m/%d/%Y").strftime("%Y-%m-%d") if raw_created else None
            except ValueError:
                ir_created_date = raw_created or None

            def _f(val):
                try:
                    return float(str(val).replace(",", "").replace("$", "")) if val else 0.0
                except Exception:
                    return 0.0

            opp_ref      = (row.get("Opportunity Ref") or "").strip() or None
            opp_name     = (row.get("Opportunity Name") or "").strip()
            account      = (row.get("Account") or row.get("Account Name: Account Name") or "").strip() or None
            value_usd    = _f(row.get("Amount") or row.get("PRM Revenue"))
            gp           = _f(row.get("GP") or row.get("PRM Profit"))
            project_cost = _f(row.get("Project Cost") or row.get("PRM Cost"))
            sa_owner     = (row.get("SA Owner") or row.get("Services Solution Architect: Full Name") or "").strip() or None
            sales_org    = (row.get("Sales Org") or row.get("Sales P&L") or "").strip() or None
            ir_status    = raw_status or None
            internal_req = (row.get("Internal Request ID") or "").strip() or None
            sq_number    = (row.get("SQ Number") or row.get("SVQ") or "").strip() or None
            sf_link      = (row.get("SF Link") or row.get("Salesforce URL") or "").strip() or None
            sharepoint_link = (row.get("SharePoint Link") or "").strip() or None
            solution_area   = (row.get("Solution Area") or "").strip() or None

            existing = conn.execute(
                "SELECT id FROM funnel_opportunities WHERE ir_number=?", (ir_number,)
            ).fetchone()

            if existing is None:
                conn.execute("""
                    INSERT INTO funnel_opportunities
                        (ir_number, opportunity_ref, opportunity, account,
                         stage, sf_stage, ir_status,
                         value_usd, gp, project_cost, close_date, ir_created_date,
                         sa_owner, sales_org, solution_area,
                         internal_request_id, sq_number, sf_link, sharepoint_link,
                         created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))
                """, (ir_number, opp_ref, opp_name, account,
                      stage, sf_stage, ir_status,
                      value_usd, gp, project_cost, close_date, ir_created_date,
                      sa_owner, sales_org, solution_area,
                      internal_req, sq_number, sf_link, sharepoint_link))
                inserted += 1
            else:
                conn.execute("""
                    UPDATE funnel_opportunities SET
                        opportunity_ref=?, opportunity=?, account=?,
                        stage=?, sf_stage=?, ir_status=?,
                        value_usd=?, gp=?, project_cost=?, close_date=?,
                        ir_created_date=COALESCE(NULLIF(?,''), ir_created_date),
                        sa_owner=?, sales_org=?,
                        solution_area=COALESCE(NULLIF(?,''), solution_area),
                        internal_request_id=COALESCE(NULLIF(?,''), internal_request_id),
                        sq_number=COALESCE(NULLIF(?,''), sq_number),
                        sf_link=COALESCE(NULLIF(?,''), sf_link),
                        sharepoint_link=COALESCE(NULLIF(?,''), sharepoint_link),
                        updated_at=datetime('now')
                    WHERE ir_number=?
                """, (opp_ref, opp_name, account,
                      stage, sf_stage, ir_status,
                      value_usd, gp, project_cost, close_date,
                      ir_created_date,
                      sa_owner, sales_org,
                      solution_area,
                      internal_req,
                      sq_number,
                      sf_link,
                      sharepoint_link,
                      ir_number))
                updated += 1

        conn.commit()
    except Exception as e:
        conn.rollback()
        flash(f"Database error during import: {e}", "error")
        return redirect(url_for("admin_update"))
    finally:
        conn.close()

    flash(
        f"Salesforce CSV imported — {inserted} inserted, {updated} updated, {skipped} skipped.",
        "success"
    )
    return redirect(url_for("admin_update"))


@app.route("/admin/upload/catalog", methods=["POST"])
@login_required
def upload_catalog():
    """Upload WWT Master Service Catalog .xlsx and re-import all 3 catalog tables."""
    import tempfile
    import os as _os
    from import_catalog import import_catalog as _import_catalog

    f = request.files.get("file")
    if not f or not f.filename.endswith(".xlsx"):
        flash("Please upload a valid .xlsx file.", "error")
        return redirect(url_for("admin_update"))

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp_path = tmp.name
            f.save(tmp_path)

        stats = _import_catalog(tmp_path)
        flash(
            f"Service Catalog imported — "
            f"{stats['catalog_items']} items ({stats['catalog_active']} active), "
            f"{stats['roles']} roles, "
            f"{stats['emea_rates']} EMEA rates.",
            "success"
        )
    except FileNotFoundError as e:
        flash(f"File error: {e}", "error")
    except Exception as e:
        flash(f"Catalog import failed: {e}", "error")
    finally:
        if tmp_path and _os.path.exists(tmp_path):
            _os.unlink(tmp_path)

    return redirect(url_for("admin_update"))


@app.route("/admin/upload/productized-services", methods=["POST"])
@login_required
def upload_productized_services():
    """Upload Productized Services CSV and upsert into productized_services table."""
    import csv as _csv
    import io

    VALID_STATUSES = {"Active", "Draft", "Deprecated", "Pending Approval"}

    f = request.files.get("file")
    if not f or not f.filename.endswith(".csv"):
        flash("Please upload a valid .csv file.", "error")
        return redirect(url_for("admin_update"))

    try:
        raw = f.read()
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                content = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            flash("Could not decode CSV — unsupported file encoding.", "error")
            return redirect(url_for("admin_update"))
        reader = _csv.DictReader(io.StringIO(content))
        rows   = list(reader)
    except Exception as e:
        flash(f"CSV parse error: {e}", "error")
        return redirect(url_for("admin_update"))

    inserted = 0
    updated  = 0
    skipped  = 0

    conn = db.get_connection()
    try:
        for row in rows:
            code = (row.get("product_code") or "").strip()
            name = (row.get("product_name") or "").strip()
            if not code or not name:
                skipped += 1
                continue

            def _f(v):
                try:
                    return float(str(v).replace(",", "")) if v else 0.0
                except Exception:
                    return 0.0

            def _i(v):
                try:
                    return int(str(v).strip()) if v else 0
                except Exception:
                    return 0

            status = (row.get("status") or "Active").strip()
            if status not in VALID_STATUSES:
                status = "Active"

            category       = (row.get("category") or "").strip() or None
            version        = (row.get("version") or "1.0").strip()
            base_price     = _f(row.get("base_price"))
            margin_pct     = _f(row.get("margin_pct"))
            units_sold     = _i(row.get("units_sold"))
            last_sold_date = (row.get("last_sold_date") or "").strip() or None
            description    = (row.get("description") or "").strip() or None

            existing = conn.execute(
                "SELECT id FROM productized_services WHERE product_code=?", (code,)
            ).fetchone()

            if existing is None:
                conn.execute("""
                    INSERT INTO productized_services
                        (product_code, product_name, category, status, version,
                         base_price, margin_pct, units_sold, last_sold_date, description)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (code, name, category, status, version,
                      base_price, margin_pct, units_sold, last_sold_date, description))
                inserted += 1
            else:
                conn.execute("""
                    UPDATE productized_services SET
                        product_name=?, category=?, status=?, version=?,
                        base_price=?, margin_pct=?, units_sold=?,
                        last_sold_date=?, description=?
                    WHERE product_code=?
                """, (name, category, status, version,
                      base_price, margin_pct, units_sold,
                      last_sold_date, description, code))
                updated += 1

        conn.commit()
    except Exception as e:
        conn.rollback()
        flash(f"Database error: {e}", "error")
        return redirect(url_for("admin_update"))
    finally:
        conn.close()

    flash(
        f"Productized Services imported — {inserted} inserted, {updated} updated, {skipped} skipped.",
        "success"
    )
    return redirect(url_for("admin_update"))


@app.route("/productized-services")
@login_required
def productized_services():
    """Productized Services dashboard."""
    cat    = request.args.get("category", "")
    status = request.args.get("status", "")
    sql    = "SELECT * FROM productized_services WHERE 1=1"
    params = []
    if cat:
        sql += " AND category=?"
        params.append(cat)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY category, product_name"

    rows     = db.query(sql, params)
    cats     = db.query("SELECT DISTINCT category FROM productized_services ORDER BY category")
    statuses = db.query("SELECT DISTINCT status FROM productized_services ORDER BY status")
    stats    = db.query("""
        SELECT status, COUNT(*) as cnt,
               ROUND(SUM(base_price * units_sold), 0) as revenue
        FROM productized_services GROUP BY status
    """)
    return render_template("productized_services.html",
                           rows=rows, cats=cats, statuses=statuses,
                           sel_cat=cat, sel_status=status, stats=stats)


# ================================================================== #
# JSON API ENDPOINTS                                                   #
# ================================================================== #

@app.route("/api/funnel")
def api_funnel():
    rows = db.query("SELECT * FROM funnel_opportunities ORDER BY close_date")
    return jsonify(rows)


@app.route("/api/funnel/<ir_number>", methods=["GET"])
def api_funnel_get(ir_number):
    rows = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not rows:
        abort(404)
    return jsonify(rows[0])


@app.route("/api/funnel/<ir_number>", methods=["PATCH"])
def api_funnel_patch(ir_number):
    data  = request.get_json(force=True)
    allowed = {
        "stage", "sf_stage", "workflow_stage",
        "value_usd", "gp", "close_date", "sow_commitment_date",
        "sa_owner", "solution_area",
        "blockers", "out_of_process", "next_steps",
        "opportunity_ref", "src_type",
    }
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        abort(400)

    # Auto-derive pipeline stage from workflow_stage when user changes workflow
    # (unless the caller also explicitly set stage)
    if "workflow_stage" in updates and "stage" not in updates:
        derived = db.WORKFLOW_TO_STAGE.get(updates["workflow_stage"])
        if derived:
            updates["stage"] = derived

    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [ir_number]
    db.execute(
        f"UPDATE funnel_opportunities SET {sets}, updated_at=datetime('now') WHERE ir_number=?",
        vals
    )
    return jsonify({"ok": True})


@app.route("/api/funnel/quarterly/<year>/<quarter>")
def api_quarterly_deals(year, quarter):
    """Top 10 deals for a given quarter, plus summary."""
    q_map = {"Q1": (1, 3), "Q2": (4, 6), "Q3": (7, 9), "Q4": (10, 12)}
    if quarter not in q_map:
        abort(400)
    m1, m2 = q_map[quarter]
    rows = db.query("""
        SELECT ir_number, opportunity_ref, opportunity, account,
               stage, sf_stage, ir_status, workflow_stage, value_usd, gp, close_date,
               next_steps, blockers, sa_owner, sf_link, created_at, updated_at,
               ir_created_date
        FROM funnel_opportunities
        WHERE substr(close_date,1,4) = ?
          AND CAST(substr(close_date,6,2) AS INT) BETWEEN ? AND ?
        ORDER BY value_usd DESC
        LIMIT 10
    """, (year, m1, m2))
    return jsonify(rows)


@app.route("/api/funnel/pnl/<path:sales_org>")
def api_pnl_deals(sales_org):
    """Top 10 deals for a given Sales P&L (sales_org), ordered by revenue."""
    rows = db.query("""
        SELECT ir_number, opportunity_ref, opportunity, account,
               stage, sf_stage, ir_status, workflow_stage, value_usd, gp, close_date,
               next_steps, blockers, sa_owner, sf_link, created_at, updated_at,
               ir_created_date
        FROM funnel_opportunities
        WHERE sales_org = ?
        ORDER BY value_usd DESC
        LIMIT 10
    """, (sales_org,))
    return jsonify(rows)


@app.route("/api/funnel/<ir_number>/history")
def api_funnel_history(ir_number):
    """Returns timeline history for a specific opportunity."""
    rows = db.query(
        """SELECT * FROM opportunity_history
           WHERE ir_number=?
           ORDER BY created_at ASC""",
        (ir_number,)
    )
    return jsonify(rows)


@app.route("/api/funnel/history/<int:entry_id>", methods=["PATCH"])
def api_patch_history(entry_id):
    """Edit title and/or detail of a history entry."""
    data = request.get_json(force=True)
    allowed = {"title", "detail"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        abort(400)
    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [entry_id]
    db.execute(f"UPDATE opportunity_history SET {sets} WHERE id=?", vals)
    return jsonify({"ok": True})


@app.route("/api/funnel/history/<int:entry_id>", methods=["DELETE"])
def api_delete_history(entry_id):
    """Delete a single history entry."""
    db.execute("DELETE FROM opportunity_history WHERE id=?", (entry_id,))
    return jsonify({"ok": True})


@app.route("/api/funnel/<ir_number>/history", methods=["POST"])
def api_create_history(ir_number):
    """Manually create a new history/timeline entry for a deal."""
    data = request.get_json(force=True)
    allowed_event_types = {"stage_change", "note", "blocker", "action", "milestone"}
    title          = (data.get("title") or "").strip()
    detail         = (data.get("detail") or "").strip()
    stage          = (data.get("stage") or "").strip() or None
    workflow_stage = (data.get("workflow_stage") or "").strip() or None
    event_type     = (data.get("event_type") or "note").strip()
    if not title:
        abort(400, "title is required")
    if event_type not in allowed_event_types:
        event_type = "note"
    conn = db.get_connection()
    cur  = conn.execute(
        """INSERT INTO opportunity_history
           (ir_number, stage, workflow_stage, event_type, title, detail, source_skill)
           VALUES (?, ?, ?, ?, ?, ?, 'manual')""",
        (ir_number, stage, workflow_stage, event_type, title, detail)
    )
    conn.commit()
    row_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": row_id}), 201


@app.route("/api/funnel/backlog/<category>")
def api_backlog_deals(category):
    """Return deals for a specific backlog category, enriched with timeline metadata."""
    from datetime import date, timedelta
    today = date.today().isoformat()
    today_30 = (date.today() + timedelta(days=30)).isoformat()

    _base = """
        SELECT f.ir_number, f.opportunity_ref, f.opportunity, f.account,
               f.stage, f.sf_stage, f.ir_status, f.workflow_stage,
               f.value_usd, f.gp, f.close_date, f.sa_owner, f.sf_link,
               f.next_steps, f.blockers, f.out_of_process,
               f.created_at, f.updated_at, f.ir_created_date,
               f.sharepoint_link, f.sales_org
        FROM funnel_opportunities f
    """
    _active = " AND f.stage NOT IN ('Won','Lost','Closed-Lost') "

    cat_map = {
        "stage-mismatch": _base + """
            WHERE f.sf_stage IN ('Closed Won','Closed-Not Won')
        """ + _active + " ORDER BY f.value_usd DESC",

        "past-close": _base + """
            WHERE f.close_date < ?
              AND f.close_date IS NOT NULL
        """ + _active + " ORDER BY f.close_date ASC",

        "never-worked": _base + """
            WHERE f.ir_number IN (
                SELECT h.ir_number FROM opportunity_history h
                WHERE f.ir_number = h.ir_number
                GROUP BY h.ir_number
                HAVING SUM(CASE WHEN h.source_skill != 'sf-reconcile' THEN 1 ELSE 0 END) = 0
            )
        """ + _active + " ORDER BY f.value_usd DESC",

        "stage-regressed": _base + """
            WHERE f.ir_number IN (
                SELECT DISTINCT h.ir_number FROM opportunity_history h
                WHERE h.event_type = 'stage_change'
                  AND h.title LIKE '%→ Intake'
            )
        """ + _active + " ORDER BY f.value_usd DESC",

        "has-blockers": _base + """
            WHERE f.blockers != '' AND f.blockers IS NOT NULL
        """ + _active + " ORDER BY f.value_usd DESC",

        "out-of-process": _base + """
            WHERE f.out_of_process != '' AND f.out_of_process IS NOT NULL
        """ + _active + " ORDER BY f.value_usd DESC",

        "aging-90": _base + """
            WHERE f.ir_created_date IS NOT NULL
              AND julianday('now') - julianday(f.ir_created_date) > 90
        """ + _active + " ORDER BY f.ir_created_date ASC",

        "missing-financials": _base + """
            WHERE (f.value_usd IS NULL OR f.value_usd = 0)
        """ + _active + " ORDER BY f.close_date ASC",

        "closing-30d": _base + """
            WHERE f.close_date BETWEEN ? AND ?
        """ + _active + " ORDER BY f.close_date ASC",

        "no-close-date": _base + """
            WHERE (f.close_date IS NULL OR f.close_date = '')
        """ + _active + " ORDER BY f.value_usd DESC",
    }

    sql = cat_map.get(category)
    if not sql:
        abort(400)

    # Build params based on placeholders
    params = []
    if category == "past-close":
        params = [today]
    elif category == "closing-30d":
        params = [today, today_30]

    deals = db.query(sql, params)

    # Enrich each deal with timeline summary
    for d in deals:
        hist = db.query("""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN source_skill = 'sf-reconcile' THEN 1 ELSE 0 END) as sf_events,
                   SUM(CASE WHEN source_skill != 'sf-reconcile' THEN 1 ELSE 0 END) as manual_events,
                   MAX(created_at) as last_event
            FROM opportunity_history WHERE ir_number = ?
        """, (d["ir_number"],))
        h = hist[0] if hist else {}
        d["timeline_total"] = h.get("total", 0) or 0
        d["timeline_manual"] = h.get("manual_events", 0) or 0
        d["timeline_last"] = h.get("last_event", "")

        # Last meaningful event title
        last_evt = db.query("""
            SELECT title, source_skill FROM opportunity_history
            WHERE ir_number = ? ORDER BY created_at DESC LIMIT 1
        """, (d["ir_number"],))
        d["timeline_last_title"] = last_evt[0]["title"] if last_evt else ""
        d["timeline_last_skill"] = last_evt[0]["source_skill"] if last_evt else ""

        # Generate smart recommendation
        d["recommendation"] = _backlog_recommendation(category, d)

    return jsonify(deals)


def _backlog_recommendation(category, d):
    """Generate a smart recommendation based on category + deal state."""
    sf = d.get("sf_stage", "") or ""
    manual = d.get("timeline_manual", 0)
    val = d.get("value_usd") or 0

    if category == "stage-mismatch":
        if "Won" in sf:
            return "Process as Won — run /win-process"
        return "Confirm with AE — move to Lost or re-engage"

    if category == "past-close":
        if manual == 0:
            return "Never worked — contact AE for updated close date"
        return "Close date passed — request updated date from AE"

    if category == "never-worked":
        if val > 100000:
            return "High-value untriaged — review immediately"
        if val == 0:
            return "Needs financial data before triage"
        return "Imported only — triage and assign next steps"

    if category == "stage-regressed":
        if d.get("blockers"):
            return "Resolve blockers to re-advance stage"
        return "Stage was corrected by reconciliation — verify current status with AE"

    if category == "has-blockers":
        return "Resolve or escalate blockers to unblock deal"

    if category == "out-of-process":
        return "Review advisory flags — compliance or process gap"

    if category == "aging-90":
        if manual == 0:
            return "Stale and never worked — confirm still active with AE"
        return "Aging deal — escalate or close if no longer viable"

    if category == "missing-financials":
        return "Request revenue/cost estimate from AE"

    if category == "closing-30d":
        if manual == 0:
            return "Closing soon with no engagement — verify deal status"
        return "Pre-close readiness — confirm SoW/PO status"

    if category == "no-close-date":
        return "Request estimated close date from AE"

    return ""


@app.route("/api/service-catalog")
def api_service_catalog():
    rows = db.query("SELECT * FROM service_catalog WHERE active=1 ORDER BY solution_area, service_name")
    return jsonify(rows)


@app.route("/api/productized-services")
def api_productized():
    rows = db.query("SELECT * FROM productized_services ORDER BY category, product_name")
    return jsonify(rows)


@app.route("/api/summary")
def api_summary():
    return jsonify(_pipeline_summary())


# ================================================================== #
# Ask Claude API                                                       #
# ================================================================== #

# Standard prompt templates — referenced by key from the frontend
STANDARD_PROMPTS = {
    "notable": (
        "Create a WWT-standard Notable entry for this IR based on its current "
        "workflow stage and milestone history. "
        "Format as a concise bullet — e.g. 'Requirements reviewed and locked — [date]'. "
        "Generate all notables that are appropriate given the current stage. "
        "If a date is uncertain, mark it TBD and flag it for Avinash to confirm."
    ),
    "ir_comment": (
        "Generate a complete WWT IR Comment for this opportunity. "
        "This comment should be suitable for GSO, Legal, Contracts, and Deals Review. "
        "Include: current date, SSA name (Avinash Gautam), workflow status, "
        "contract vehicle (confirmed or TBD), near/offshore confirmation (confirmed or TBD), "
        "any instructions or flags for GSO / Legal / Contracts / Deals Review teams, "
        "and a bulleted next-steps list. "
        "Use the IR comment template format."
    ),
    "ae_email": (
        "Draft a professional email from Avinash Gautam to the Account Executive "
        "sharing the Statement of Work for this opportunity. "
        "Include: a brief deal overview, full financial details (revenue, gross profit, "
        "GM%), current SoW status and version, any open items the AE needs to action "
        "(contract vehicle confirmation, near/offshore, customer acceptance), "
        "and clear next steps with owners. "
        "Subject line format: RE: [Opportunity Name] — SoW for Review"
    ),
}


def _strip_names(text: str) -> str:
    """Remove likely personal names (adjacent Title Case word pairs) from text.

    Replaces patterns like 'John Smith' or 'Sarah Connor' with '[stakeholder]'.
    Leaves acronyms, org names, and common words intact.
    """
    import re as _re
    KEEP = {
        'The','A','An','For','In','On','At','To','And','Or','With','From','By',
        'Of','Per','Via','Is','Are','Was','Will','Has','Have','Had','Not','Be',
        'This','That','Our','WWT','SOW','SoW','RTM','AWS','GCP','Azure','SLED',
        'Salesforce','SharePoint','New','York','New','Jersey','Port','Authority',
        'Deal','Stage','Review','Complete','Close','Date','Next','Steps','SoW',
        'Deals','Internal','Solution','Client','Customer','Contract','Pending',
        'Final','Federal','State','City','County','School','District','University',
    }
    def _maybe_replace(m):
        w1, w2 = m.group(1), m.group(2)
        if w1 not in KEEP and w2 not in KEEP and len(w1) > 1 and len(w2) > 1:
            return "[stakeholder]"
        return m.group(0)
    return _re.sub(r'\b([A-Z][a-z]{1,})\s+([A-Z][a-z]{1,})\b', _maybe_replace, text)


def _fmt_close_date(d: str) -> str:
    """Format YYYY-MM-DD as M/D/YYYY."""
    try:
        from datetime import datetime as _dt
        return _dt.strptime(d, "%Y-%m-%d").strftime("%-m/%-d/%Y")
    except Exception:
        return d


def _generate_notable(ir_number: str) -> str:
    """Generate an executive-summary Notable from DB + timeline data.

    Sections:
      Header → Financials → Stage → Executive Summary →
      Recent Activity → Close Date Changes → Blockers (no names) → Next Steps
    """
    from datetime import date
    opps = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not opps:
        return f"No opportunity found for IR {ir_number}."
    o      = opps[0]
    today  = date.today().strftime("%b %d, %Y")
    rev    = o.get("value_usd") or 0
    gp     = o.get("gp") or 0
    gm     = round((gp / rev * 100), 1) if rev else 0
    workflow = o.get("workflow_stage") or o.get("stage") or "TBD"
    stage    = o.get("stage") or "TBD"

    # ── Pull timeline history (most recent 15 entries) ────────────── #
    history = db.query(
        """SELECT event_type, title, detail, created_at
           FROM opportunity_history
           WHERE ir_number = ?
           ORDER BY created_at DESC
           LIMIT 15""",
        (ir_number,)
    )

    # ── Find close date changes from field_change events ──────────── #
    close_changes = []
    for h in history:
        if h["event_type"] == "field_change" and h.get("detail"):
            for line in h["detail"].split("\n"):
                if "Close Date" in line and "→" in line:
                    close_changes.append(line.strip())

    # ── Collect meaningful recent activity (non-field-change) ─────── #
    _SKIP_TITLE_PREFIXES = ("Stage corrected", "Updated:", "Auto-corrected")
    recent_events = []
    for h in history:
        if h["event_type"] in ("field_change",):
            continue
        title = (h.get("title") or "").strip()
        if not title:
            continue
        if any(title.startswith(p) for p in _SKIP_TITLE_PREFIXES):
            continue
        try:
            from datetime import datetime as _dt2
            dt = _dt2.strptime(h["created_at"][:19], "%Y-%m-%dT%H:%M:%S")
            date_tag = dt.strftime("%-m/%-d/%Y")
        except Exception:
            date_tag = h["created_at"][:10]
        recent_events.append(f"{_strip_names(title)} — {date_tag}")
        if len(recent_events) >= 5:
            break

    # ── Milestone text for current workflow ───────────────────────── #
    milestone_map = {
        "Intake":                      "IR received — requirements gathering initiated",
        "Requirements Gathering":      "Requirements gathering in progress",
        "Requirements Lockdown":       "Requirements reviewed and locked",
        "Proposal Development":        "Proposal development underway",
        "Proposal Solution Lockdown":  "Proposal solution locked — pending internal review",
        "Internal Review":             "Internal review in progress",
        "Deals Review Complete":       "Deals Review completed — cleared for delivery",
        "Proposal Delivery":           "Proposal delivered to customer",
        "Pending Client Presentation": "Pending client presentation",
        "Revisions in Progress":       "Customer feedback received — revisions in progress",
        "Client Accepted":             "Proposal accepted by customer",
        "SoW Draft in Progress":       "SoW drafting in progress",
        "Solution Lockdown":           "Solution locked — SoW authoring underway",
        "SoW Internal Review":         "SoW in internal review",
        "Estimate Created":            "Cost estimate created",
        "SoW Created":                 "SoW created — pending review",
        "RLDR Complete":               "RLDR (Risk & Legal Deal Review) completed",
        "SLDR Complete":               "SLDR (Solution Leadership Deal Review) completed",
        "SoW Submitted":               "SoW submitted to customer — awaiting acceptance",
        "SoW Accepted":                "SoW accepted by customer — pending contract execution",
        "Preliminary Win":             "Preliminary win — contract execution in progress",
        "Closed-Won":                  "Deal Closed-Won — contract executed",
        "Closed-Not Won":              "Deal Closed — not won",
    }
    milestone_text = milestone_map.get(workflow, f"Active — {workflow}")

    # ── Build executive summary sentence ──────────────────────────── #
    exec_parts = [milestone_text]
    if o.get("close_date"):
        exec_parts.append(f"target close {_fmt_close_date(o['close_date'])}")
    if rev:
        exec_parts.append(f"${rev:,.0f} revenue / ${gp:,.0f} GP ({gm}% GM)")
    exec_summary = ".  ".join(exec_parts) + "."

    # Append latest next step to summary (first non-empty line)
    if o.get("next_steps"):
        ns_lines = [l.strip() for l in o["next_steps"].split("\n") if l.strip()]
        if ns_lines:
            # Take the most recent dated entry (last added = last line with date prefix)
            exec_summary += f"  Immediate next step: {ns_lines[-1].lstrip('•·- ')}"

    # ── Assemble output ───────────────────────────────────────────── #
    lines = []
    lines.append(f"NOTABLE — {o['opportunity']}")
    lines.append(f"IR: {o['ir_number']}  |  OP Ref: {o['opportunity_ref'] or 'TBD'}  |  {today}")
    lines.append("─" * 60)
    lines.append("")

    # Executive Summary
    lines.append("EXECUTIVE SUMMARY")
    lines.append(f"  {exec_summary}")
    lines.append("")

    # Financials
    lines.append("FINANCIALS")
    lines.append(f"  Revenue  : ${rev:,.0f}")
    lines.append(f"  GP       : ${gp:,.0f}  ({gm}% GM)")
    if o.get("project_cost") is not None:
        lines.append(f"  Cost     : ${o['project_cost']:,.0f}")
    if o.get("project_margin") is not None:
        lines.append(f"  Margin   : {o['project_margin']}%")
    if o.get("accrual"):
        lines.append(f"  Accrual  : {o['accrual']}")
    if o.get("sales_org"):
        lines.append(f"  Sales Org: {o['sales_org']}")
    if o.get("sq_number"):
        lines.append(f"  SQ #     : {o['sq_number']}")
    if o.get("close_date"):
        lines.append(f"  Close    : {_fmt_close_date(o['close_date'])}")
    if o.get("sow_commitment_date"):
        lines.append(f"  SoW Due  : {o['sow_commitment_date']}")
    lines.append("")

    # Stage
    lines.append("STAGE")
    lines.append(f"  Pipeline : {stage}")
    lines.append(f"  SF Stage : {o.get('sf_stage') or 'TBD'}")
    lines.append(f"  Workflow : {workflow}")
    lines.append("")

    # Recent Activity (from timeline)
    if recent_events:
        lines.append("RECENT ACTIVITY")
        for e in recent_events:
            lines.append(f"  • {e}")
        lines.append("")

    # Close Date Changes
    if close_changes:
        lines.append("CLOSE DATE CHANGES")
        for c in close_changes:
            # Strip "📅 Close Date: " prefix for clean display
            clean = c.replace("📅 Close Date:", "").replace("📅 Close Date :", "").strip()
            lines.append(f"  • {clean}")
        lines.append("")

    # Gate Process Notes
    gate_notes = []
    if workflow in ("RLDR Complete", "SLDR Complete"):
        gate_notes.append(f"{workflow} — {today}")
    sow_stages = {"SoW Created","SoW Internal Review","SoW Submitted",
                  "RLDR Complete","SLDR Complete","SoW Accepted"}
    if rev >= 250000 and workflow in sow_stages:
        gate_notes.append(f"250K+ SoW Review required — deal value ${rev:,.0f}")
    if gate_notes:
        lines.append("GATE PROCESS")
        for g in gate_notes:
            lines.append(f"  • {g}")
        lines.append("")

    # Blockers — names stripped
    if o.get("blockers"):
        raw_blockers = [b.strip() for b in o["blockers"].split("\n") if b.strip()]
        if raw_blockers:
            lines.append("BLOCKERS")
            for b in raw_blockers:
                lines.append(f"  • {_strip_names(b)}")
            lines.append("")

    # Next Steps — latest entries, names stripped
    lines.append("NEXT STEPS")
    if o.get("next_steps"):
        ns_lines = [l.strip() for l in o["next_steps"].split("\n") if l.strip()]
        for s in ns_lines:
            lines.append(f"  • {_strip_names(s)}")
    else:
        lines.append("  • TBD — update next steps in pipeline tracker")

    return "\n".join(lines)


def _generate_ir_comment(ir_number: str) -> str:
    """Generate a WWT standard IR Comment from DB data, keyed by workflow stage.
    Templates sourced from:
    https://wwt.sharepoint.com/sites/EngagementServicesWiki/SitePages/Standard-IR-Comments.aspx
    No API call required.
    """
    from datetime import date
    opps = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not opps:
        return f"No opportunity found for IR {ir_number}."
    o = opps[0]
    today     = date.today().strftime("%b %d, %Y")
    workflow  = o.get("workflow_stage") or o.get("stage") or "TBD"
    sa        = o.get("sa_owner") or "Avinash Gautam"
    rev       = o.get("value_usd") or 0
    gp        = o.get("gp") or 0
    gm        = round((gp / rev * 100), 1) if rev else 0

    # ── Standard comment body keyed by workflow stage ─────────────── #
    # Source: Standard IR Comments wiki page (last updated Mar 6, 2026)
    stage_comments = {
        "Intake": [
            "Solution intake in progress.",
            "",
            "Waiting for information to complete Solutions Intake.",
            "",
            "ADVISE: Once intake is complete, update IR Owner to SSA and set "
            "IR Status to Solutions Team Working.",
        ],
        "Requirements Gathering": [
            f"Solutions Intake completed. Assigning {sa} as SSA.",
            "",
            "Transformation Architecture team, please:",
            "  • Scope/Requirement Review",
            "  • Create WBS in Deals/Solutions app",
            "  • Review/Expand WBS in Deals/Solutions app to the task level",
            "  • Add/Update Technical Leadership Hours",
            "",
            "Once updates are completed, assign to SSA by changing IR Owner to "
            f"[{sa}] and setting IR Status to Solutions Team Working.",
        ],
        "Requirements Lockdown": [
            "Requirements reviewed and locked.",
            "",
            "GSO: Please prepare SOW and SQ and return to SSA for review.",
            "When SQ is complete please set the IR to Closed/Submitted.",
        ],
        "Proposal Development": [
            f"SSA ({sa}) — Proposal development in progress.",
            "",
            "GSO: Please prepare SOW and SQ and return to SSA for review.",
        ],
        "Proposal Solution Lockdown": [
            "Proposal solution locked — proceeding to internal review.",
            "",
            "Deal Review: Please review this engagement.",
        ],
        "Internal Review": [
            "Internal review in progress.",
            "",
            "Deal Review: Please review this engagement.",
        ],
        "Deals Review Complete": [
            "Deal Review completed. Approved.",
            "<insert any improvement recommendations if applicable>",
        ],
        "Proposal Delivery": [
            f"Presented SOW and pricing to [client contact(s)].",
            f"Provided SOW and pricing to Sales.",
        ],
        "Pending Client Presentation": [
            "SOW and pricing delivered. Pending client presentation — awaiting scheduling.",
        ],
        "Revisions in Progress": [
            "Customer feedback received. Revisions in progress.",
            "",
            "GSO: Please amend SQ or SOW — [add details of requested changes].",
        ],
        "Client Accepted": [
            "Client has accepted the SOW and pricing.",
            "",
            "GSO: Please set status to Closed Submitted, no further action required at this time.",
        ],
        "SoW Draft in Progress": [
            "GSO: Please prepare SOW and SQ and return to SSA for review.",
            "When SQ is complete please set the IR to Closed/Submitted.",
        ],
        "Solution Lockdown": [
            "Solution locked — SoW authoring underway.",
            "",
            "GSO: Please prepare SOW and SQ and return to SSA for review.",
        ],
        "SoW Internal Review": [
            "Deal Review: Please review this engagement.",
        ],
        "Estimate Created": [
            "GSO: Please create SQ based on the estimation spreadsheet.",
            "The preliminary proposal has been provided to Sales.",
            "When SQ is complete please set the IR to Closed/Submitted.",
        ],
        "SoW Created": [
            "SoW created — pending review.",
            "",
            "GSO: Please prepare SOW and SQ and return to SSA for review.",
        ],
        "RLDR Complete": [
            "Deal Review completed. Approved.",
            "<insert any improvement recommendations if applicable>",
            "",
            "RLDR (Risk & Legal Deal Review) completed.",
        ],
        "SLDR Complete": [
            "Deal Review completed. Approved pending solution leader approval.",
            "",
            "Solution leader <First Last> approved.",
            "SLDR (Solution Leadership Deal Review) completed.",
        ],
        "SoW Submitted": [
            "Presented SOW and pricing to [client contact(s)].",
            "Provided SOW and pricing to Sales.",
            "",
            "GSO: Please set status to Closed Submitted, no further action required at this time.",
        ],
        "SoW Accepted": [
            "SOW accepted by customer.",
            "",
            "GSO: Please set status to Closed Submitted, no further action required at this time.",
        ],
        "Preliminary Win": [
            "GSO: Please win this engagement.",
        ],
        "Closed-Won": [
            "Engagement won. Contract executed.",
            "",
            "GSO: Please win this engagement.",
        ],
        "Closed-Not Won": [
            "Engagement closed — not won.",
        ],
    }

    # Routing advisories appended per stage
    routing_notes = {
        "Requirements Gathering": (
            "Routing to Domain Architect (DA). Include only bullet points that apply:\n"
            "  • Create WBS in Deals/Solutions app\n"
            "  • Technical Review/Edit WBS\n"
            "  • Review/Expand WBS to task level\n"
            "  • Add/Update Technical Leadership Hours\n"
            "  • Scope/Requirement Review\n"
            "  • Review Partner SOW for accuracy/completeness"
        ),
        "Proposal Solution Lockdown": "Routing to Deal Review: Deal Review: Please review this engagement.",
        "Internal Review":           "Routing to Deal Review: Deal Review: Please review this engagement.",
        "SoW Internal Review":       "Routing to Deal Review: Deal Review: Please review this engagement.",
        "SoW Draft in Progress": (
            "Routing to GSO Specialist:\n"
            "  GSO: Please prepare SOW and SQ and return to SSA for review."
        ),
        "Solution Lockdown": (
            "Routing to GSO Specialist:\n"
            "  GSO: Please prepare SOW and SQ and return to SSA for review."
        ),
        "Estimate Created": (
            "Routing to GSO Specialist:\n"
            "  GSO: Please create SQ based on the estimation spreadsheet."
        ),
        "Preliminary Win": "Routing to GSO: GSO: Please win this engagement.",
        "Closed-Won":      "Routing to GSO: GSO: Please win this engagement.",
    }

    comment_lines = stage_comments.get(workflow, [f"[No standard template for stage: {workflow} — draft manually]"])
    routing       = routing_notes.get(workflow, "")

    lines = []
    lines.append(f"{today} — SSA: {sa}")
    lines.append("─" * 60)
    lines.append("")
    lines.append(f"Opportunity : {o.get('opportunity') or 'TBD'}")
    lines.append(f"Account     : {o.get('account') or 'TBD'}")
    lines.append(f"IR Number   : {ir_number}")
    lines.append(f"OP Ref      : {o.get('opportunity_ref') or 'TBD'}")
    lines.append(f"Revenue     : ${rev:,.0f}  |  GP: ${gp:,.0f}  ({gm}% GM)")
    lines.append(f"Close Date  : {o.get('close_date') or 'TBD'}")
    lines.append("")
    lines.append(f"Status      : {workflow}")
    lines.append(f"SF Stage    : {o.get('sf_stage') or 'TBD'}")
    lines.append("")
    lines.append("─" * 60)
    lines.append("STANDARD IR COMMENT")
    lines.append("─" * 60)
    lines.append("")
    lines.extend(comment_lines)

    if routing:
        lines.append("")
        lines.append("─" * 60)
        lines.append("ROUTING ADVISORY")
        lines.append("─" * 60)
        lines.append(routing)

    if o.get("next_steps"):
        lines.append("")
        lines.append("─" * 60)
        lines.append("NEXT STEPS")
        lines.append("─" * 60)
        for s in o["next_steps"].split("\n"):
            if s.strip():
                lines.append(f"  • {s.strip()}")

    if o.get("blockers"):
        lines.append("")
        lines.append("─" * 60)
        lines.append("BLOCKERS")
        lines.append("─" * 60)
        for b in o["blockers"].split("\n"):
            if b.strip():
                lines.append(f"  • {b.strip()}")

    lines.append("")
    lines.append("─" * 60)
    lines.append("SOURCE: Standard IR Comments — "
                 "https://wwt.sharepoint.com/sites/EngagementServicesWiki/SitePages/Standard-IR-Comments.aspx")

    return "\n".join(lines)


def _generate_ae_email(ir_number: str) -> str:
    """Generate a standard AE email from DB data — no API call required."""
    from datetime import date
    opps = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not opps:
        return f"No opportunity found for IR {ir_number}."
    o = opps[0]
    today = date.today().strftime("%b %d, %Y")

    rev            = o.get("value_usd") or 0
    gp             = o.get("gp") or 0
    gm             = round((gp / rev * 100), 1) if rev else 0

    # Use actual DB columns; fall back to computed values when absent
    project_cost   = o.get("project_cost")
    if project_cost is None:
        project_cost = rev - gp
    project_margin = o.get("project_margin") or gm
    accrual        = o.get("accrual") or "TBD — confirm with finance"
    sales_org      = o.get("sales_org") or o.get("account") or "TBD"
    sq_num         = o.get("sq_number") or "TBD"
    sq_link_val    = o.get("sq_link") or "TBD — add SQ link from Service Quoting app"

    # Salesforce IR deep-link — prefer stored sf_link, fall back to search URL
    sf_link = o.get("sf_link") or f"https://wwt.my.salesforce.com/_ui/search/ui/UnifiedSearchResults?str={ir_number}"

    # Capability: map solution area to WWT capability label
    capability_map = {
        "Networking":          "IS-Deployment Services",
        "Networking Services": "IS-Deployment Services",
        "Security":            "IS-Security Services",
        "Cloud":               "IS-Cloud Services",
        "Data Center":         "IS-Data Center Services",
        "Collaboration":       "IS-Collaboration Services",
        "Compute":             "IS-Compute Services",
        "Storage":             "IS-Storage Services",
    }
    solution_area = o.get("solution_area") or "TBD"
    capability = capability_map.get(solution_area, f"IS-{solution_area} Services" if solution_area != "TBD" else "TBD")

    lines = []
    lines.append("[AE Name],")
    lines.append("")
    lines.append("Attached is the WWT SoW and financial details. Please review and reply if any changes are needed.")
    lines.append("")
    lines.append("Financial Details:")
    lines.append(f"  IR Link           : {sf_link}")
    lines.append(f"  Service Quote     : {sq_link_val}  ({sq_num})")
    lines.append(f"  Opportunity Name  : {o.get('opportunity') or 'TBD'}")
    lines.append(f"  Sales Organization: {sales_org}")
    lines.append(f"  Solution Area     : {solution_area}")
    lines.append(f"  Solution Architect: Avinash Gautam")
    lines.append(f"  SOW Price         : TBD — confirm with contracts")
    lines.append(f"  CIF Accrual       : {accrual}")
    lines.append(f"  Project Revenue   : ${rev:,.2f}")
    lines.append(f"  Project Cost      : ${project_cost:,.2f}")
    lines.append(f"  Project GP        : ${gp:,.2f}")
    lines.append(f"  Project Margin    : {project_margin}%")
    lines.append(f"  Capability        : {capability}")
    lines.append("")
    lines.append("Please confirm the following before we proceed:")
    lines.append("  • Contract vehicle (OTI / T&M / Fixed Fee)")
    lines.append("  • Near/Offshore delivery confirmation")
    lines.append("  • Customer acceptance of SoW scope and pricing")
    if o.get("close_date"):
        lines.append(f"  • Target close date on record: {o['close_date']}")
    if o.get("sow_commitment_date"):
        lines.append(f"  • SoW commitment date: {o['sow_commitment_date']}")
    lines.append("")
    if o.get("next_steps"):
        lines.append("Next Steps:")
        for s in o["next_steps"].split("\n"):
            if s.strip():
                lines.append(f"  • {s.strip()}")
        lines.append("")
    lines.append("Thank you,")
    lines.append("Avinash Gautam")
    lines.append("Solutions Architect — SC&E")
    lines.append("World Wide Technology")
    lines.append("")
    lines.append("─" * 60)
    lines.append(f"Generated: {today}  |  IR: {ir_number}  |  OP Ref: {o.get('opportunity_ref') or 'TBD'}")
    # Only flag items still genuinely unknown
    tbd_items = []
    if sq_num == "TBD":
        tbd_items.append("Service Quote SQ#")
    if "TBD" in str(accrual):
        tbd_items.append("CIF Accrual")
    if tbd_items:
        lines.append(f"NOTE: Update [AE Name] and confirm: {', '.join(tbd_items)} before sending.")
    else:
        lines.append("NOTE: Update [AE Name] and confirm SOW Price before sending.")

    return "\n".join(lines)


def _build_deal_context(ir_number: str) -> str:
    """Build a structured deal context block for the Claude prompt."""
    opps = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not opps:
        return f"No opportunity found for IR {ir_number}."
    o = opps[0]

    gm = round((o["gp"] / o["value_usd"] * 100), 1) if o["value_usd"] else 0

    lines = [
        "=== DEAL CONTEXT ===",
        f"Opportunity Ref  : {o['opportunity_ref'] or 'TBD'}",
        f"IR Number        : {o['ir_number']}",
        f"Opportunity Name : {o['opportunity']}",
        f"Account          : {o['account']}",
        f"SA Owner         : {o['sa_owner']}",
        f"Solution Area    : {o['solution_area']}",
        "",
        "--- Stages ---",
        f"Pipeline Stage   : {o['stage']}",
        f"SF Stage         : {o['sf_stage'] or 'TBD'}",
        f"Workflow Stage   : {o['workflow_stage'] or 'TBD'}",
        "",
        "--- Financials ---",
        f"Revenue (USD)    : ${o['value_usd']:,.0f}",
        f"Gross Profit     : ${o['gp']:,.0f}",
        f"GM %             : {gm}%",
        "",
        "--- Dates ---",
        f"Close Date       : {o['close_date'] or 'TBD'}",
        f"SoW Commit Date  : {o['sow_commitment_date'] or 'TBD'}",
    ]

    if o["blockers"]:
        lines += ["", "--- Blockers ---"]
        lines += [f"  • {b.strip()}" for b in o["blockers"].split("\n") if b.strip()]

    if o["out_of_process"]:
        lines += ["", "--- Out-of-Process Issues ---"]
        lines += [f"  • {b.strip()}" for b in o["out_of_process"].split("\n") if b.strip()]

    if o["next_steps"]:
        lines += ["", "--- Next Steps ---"]
        lines += [f"  • {s.strip()}" for s in o["next_steps"].split("\n") if s.strip()]

    lines.append("===================")
    return "\n".join(lines)


@app.route("/api/ask", methods=["POST"])
def api_ask():
    """Handle Ask panel requests.

    'notable'    → generated locally from DB data; no API key required.
    'ir_comment' → generated locally from DB data; no API key required.
    'ae_email'   → generated locally from DB data; no API key required.
    'custom'     → requires Claude API.
    """
    data       = request.get_json(force=True)
    ir_number  = data.get("ir_number", "").strip()
    prompt_key = data.get("prompt_key", "")   # notable | ir_comment | ae_email | custom
    custom_txt = data.get("custom", "").strip()

    if not ir_number:
        abort(400)

    # ── Notable: generated entirely from DB — no API call ──────────── #
    if prompt_key == "notable":
        return jsonify({"ok": True, "response": _generate_notable(ir_number)})

    # ── AE Email: generated entirely from DB — no API call ─────────── #
    if prompt_key == "ae_email":
        return jsonify({"ok": True, "response": _generate_ae_email(ir_number)})

    # ── IR Comment: generated entirely from DB — no API call ───────── #
    if prompt_key == "ir_comment":
        return jsonify({"ok": True, "response": _generate_ir_comment(ir_number)})

    # ── All other prompts require Claude API ────────────────────────── #
    if not CLAUDE_AVAILABLE:
        return jsonify({
            "ok": False,
            "error": "ANTHROPIC_API_KEY not configured. Notable is available without an API key — other prompts require one.",
        }), 503

    # Resolve prompt text
    if prompt_key in STANDARD_PROMPTS:
        user_prompt = STANDARD_PROMPTS[prompt_key]
    elif custom_txt:
        user_prompt = custom_txt
    else:
        abort(400)

    # Build context
    context = _build_deal_context(ir_number)

    try:
        message = _claude.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=1500,
            system=CLAUDE_SYSTEM,
            messages=[{
                "role": "user",
                "content": f"{context}\n\nTask:\n{user_prompt}",
            }],
        )
        return jsonify({"ok": True, "response": message.content[0].text})
    except Exception as e:
        err_str = str(e)
        # Surface a friendlier message for transient Anthropic API errors
        if "500" in err_str or "internal server error" in err_str.lower() or "overloaded" in err_str.lower():
            msg = "Anthropic API is temporarily unavailable — please try again in a moment."
        else:
            msg = err_str
        return jsonify({"ok": False, "error": msg}), 500


# ================================================================== #
# Helpers                                                              #
# ================================================================== #

def _pipeline_summary():
    stages = db.query("""
        SELECT stage,
               COUNT(*)                       as count,
               ROUND(SUM(value_usd)/1000, 1)  as value_k,
               ROUND(SUM(gp)/1000, 1)         as gp_k
        FROM funnel_opportunities
        GROUP BY stage
    """)
    total = db.query("""
        SELECT COUNT(*)                                                          as total_opps,
               ROUND(SUM(value_usd)/1000, 1)                                    as total_k,
               ROUND(SUM(gp)/1000, 1)                                           as total_gp_k,
               ROUND(SUM(CASE WHEN stage='Won' THEN value_usd ELSE 0 END)/1000,1) as won_k,
               ROUND(SUM(CASE WHEN stage='Won' THEN gp       ELSE 0 END)/1000,1) as won_gp_k,
               SUM(CASE WHEN blockers != '' AND blockers IS NOT NULL
                         AND stage NOT IN ('Won','Lost','Closed-Lost') THEN 1 ELSE 0 END)      as blocker_count
        FROM funnel_opportunities
    """)[0]
    catalog_count = db.query("SELECT COUNT(*) as cnt FROM service_catalog WHERE active=1")[0]["cnt"]
    product_count = db.query("SELECT COUNT(*) as cnt FROM productized_services WHERE status='Active'")[0]["cnt"]
    return {
        "stages":          stages,
        "total_opps":      total["total_opps"],
        "total_k":         total["total_k"],
        "total_gp_k":      total["total_gp_k"],
        "won_k":           total["won_k"],
        "won_gp_k":        total["won_gp_k"],
        "blocker_count":   total["blocker_count"],
        "catalog_items":   catalog_count,
        "active_products": product_count,
    }


# === PRODUCTIZED SERVICES QUOTING ROUTES (auto-added by skill) ===
# Added: 2026-04-16


@app.route("/api/productized-services/<product_code>")
@login_required
def api_ps_detail(product_code):
    """Full product detail with LOE breakdown."""
    prod = db.query(
        "SELECT * FROM productized_services WHERE product_code=?", (product_code,)
    )
    if not prod:
        abort(404)
    loe = db.query(
        """SELECT phase, role_title, hours_base, hours_min, hours_max, notes
           FROM productized_service_loe_details
           WHERE product_code=?
           ORDER BY phase, role_title""",
        (product_code,)
    )
    # Group LOE by phase
    from collections import defaultdict
    import json
    by_phase = defaultdict(list)
    for r in loe:
        by_phase[r["phase"]].append(dict(r))
    result = dict(prod[0])
    result["loe_by_phase"] = dict(by_phase)
    result["loe_rows"] = [dict(r) for r in loe]
    if result.get("key_documents"):
        try:
            result["key_documents"] = json.loads(result["key_documents"])
        except Exception:
            result["key_documents"] = []
    return jsonify(result)


@app.route("/api/ps/estimate", methods=["POST"])
@login_required
def api_ps_estimate():
    """AI-powered LOE estimator: match requirements → best products + hours."""
    import json, os
    data = request.get_json(force=True)
    requirements = data.get("requirements", "")
    ir_number    = data.get("ir_number", "")

    if not requirements:
        abort(400, "requirements field required")

    # Load active products with keywords
    products = db.query("""
        SELECT product_code, product_name, category, solution_area,
               fit_keywords, description, base_price, loe_total_hours
        FROM productized_services
        WHERE status IN ('Active','Draft')
    """)

    # Load LOE details for context
    loe_rows = db.query("""
        SELECT product_code, phase, role_title, hours_base
        FROM productized_service_loe_details
        ORDER BY product_code, phase
    """)
    loe_by_product = {}
    for r in loe_rows:
        loe_by_product.setdefault(r["product_code"], []).append(dict(r))

    # Build prompt for Claude
    catalog_text = ""
    for p in products:
        loe_summary = ""
        if p["product_code"] in loe_by_product:
            roles = loe_by_product[p["product_code"]]
            role_lines = [f"  {r['role_title']} ({r['phase']}): {r['hours_base']:.0f}h"
                          for r in roles[:8]]
            loe_summary = "\n".join(role_lines)
        catalog_text += (
            f"\n---\nCode: {p['product_code']}\n"
            f"Name: {p['product_name']}\n"
            f"Area: {p['solution_area']} | Category: {p['category']}\n"
            f"Keywords: {p['fit_keywords']}\n"
            f"Description: {p['description']}\n"
            f"List Price: ${p['base_price']:,.0f} | Base LOE: {p['loe_total_hours']:.0f}h\n"
            f"LOE Breakdown:\n{loe_summary}\n"
        )

    system_prompt = (
        "You are a WWT Solutions Architect assistant. Given customer requirements "
        "and a product catalog, recommend the best-fit productized service(s) and "
        "provide an adjusted LOE estimate. Return ONLY valid JSON."
    )
    user_prompt = (
        f"Customer Requirements:\n{requirements}\n\n"
        f"Available Products:{catalog_text}\n\n"
        "Return JSON with this structure:\n"
        "{\"recommendations\": [{\"product_code\": \"PS-XXX\", "
        "\"product_name\": \"...\", \"match_reason\": \"...\", "
        "\"confidence\": \"High|Medium|Low\", "
        "\"loe_estimate\": [{\"role\": \"...\", \"hours\": 0, \"phase\": \"...\"}], "
        "\"estimated_value\": 0, \"estimated_hours\": 0, "
        "\"assumptions\": \"...\", \"customization_notes\": \"...\"}]}"
    )

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        msg = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=2048,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}]
        )
        raw = msg.content[0].text.strip()
        # Strip markdown fences if present
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        result = json.loads(raw)
    except Exception as e:
        return jsonify({"error": str(e), "recommendations": []})

    return jsonify(result)


@app.route("/api/ps/quotes", methods=["GET"])
@login_required
def api_ps_quotes_list():
    """List all quotes, optionally filtered by IR number or status."""
    ir     = request.args.get("ir_number", "")
    status = request.args.get("status", "")
    sql    = "SELECT * FROM productized_service_quotes WHERE 1=1"
    params = []
    if ir:
        sql += " AND ir_number=?"
        params.append(ir)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC"
    rows = db.query(sql, params)
    return jsonify(rows)


@app.route("/api/ps/quotes", methods=["POST"])
@login_required
def api_ps_quotes_create():
    """Save a new product quote."""
    import json
    data = request.get_json(force=True)
    db.execute("""
        INSERT INTO productized_service_quotes
            (product_code, ir_number, account, opportunity, customer_requirements,
             loe_estimate, estimated_value, estimated_hours, assumptions, status, notes)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (
        data.get("product_code"), data.get("ir_number"), data.get("account"),
        data.get("opportunity"), data.get("customer_requirements"),
        json.dumps(data.get("loe_estimate", [])),
        data.get("estimated_value", 0), data.get("estimated_hours", 0),
        data.get("assumptions"), data.get("status","Draft"), data.get("notes")
    ))
    return jsonify({"ok": True})


@app.route("/api/ps/quotes/<int:quote_id>", methods=["PATCH"])
@login_required
def api_ps_quote_update(quote_id):
    """Update quote status or fields. Auto-writes ir_tracking on Proposed."""
    import json
    from datetime import datetime as _dt
    data = request.get_json(force=True)
    allowed = {"status","notes","customer_requirements","loe_estimate",
               "estimated_value","estimated_hours","assumptions","ir_number",
               "proposal_sent_date"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        abort(400)
    # Auto-stamp timestamps on status changes
    extra = {}
    now_iso = _dt.now().isoformat()
    if updates.get("status") == "Proposed":
        extra["proposed_at"] = now_iso
    if updates.get("status") == "Quoted":
        extra["quoted_at"] = now_iso
    if updates.get("status") == "Proposed" or data.get("proposal_sent_date"):
        extra["proposal_sent_date"] = now_iso
    updates.update(extra)
    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [quote_id]
    db.execute(
        f"UPDATE productized_service_quotes SET {sets}, updated_at=datetime('now') WHERE id=?",
        vals
    )
    # When status moves to Proposed, also record in ir_tracking
    if updates.get("status") == "Proposed":
        q = db.query("SELECT ir_number, product_code FROM productized_service_quotes WHERE id=?", (quote_id,))
        if q and q[0].get("ir_number") and q[0].get("product_code"):
            db.execute("""
                INSERT INTO productized_service_ir_tracking
                    (ir_number, product_code, proposal_created_date, updated_at)
                VALUES (?,?,datetime('now'),datetime('now'))
                ON CONFLICT(ir_number, product_code) DO UPDATE SET
                    proposal_created_date = excluded.proposal_created_date,
                    updated_at = excluded.updated_at
            """, (q[0]["ir_number"], q[0]["product_code"]))
    return jsonify({"ok": True})


@app.route("/api/ps/recommend/<ir_number>", methods=["POST"])
@login_required
def api_ps_recommend(ir_number):
    """Return AI recommendation text for an IR (email is sent by the skill/Claude)."""
    import json
    data = request.get_json(force=True) or {}
    product_codes = data.get("product_codes", [])

    opp = db.query(
        "SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,)
    )
    account     = opp[0]["account"]     if opp else ""
    opportunity = opp[0]["opportunity"] if opp else ""

    products = db.query(
        f"SELECT * FROM productized_services WHERE product_code IN ({','.join('?'*len(product_codes))})",
        product_codes
    ) if product_codes else []

    db.execute("""
        INSERT INTO productized_service_recommendations
            (ir_number, product_codes, email_sent)
        VALUES (?,?,0)
    """, (ir_number, json.dumps(product_codes)))

    return jsonify({{
        "ir_number":   ir_number,
        "account":     account,
        "opportunity": opportunity,
        "products":    [dict(p) for p in products]
    }})

@app.route("/api/ps/match/<ir_number>", methods=["GET"])
@login_required
def api_ps_match(ir_number):
    """Keyword-based product match for an IR — returns top 3 best-fit products."""
    opp = db.query("SELECT * FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
    if not opp:
        return jsonify({"matches": []})
    o = opp[0]
    # Build search corpus from IR fields
    corpus = " ".join(filter(None, [
        o.get("opportunity", ""), o.get("account", ""),
        o.get("solution_area", ""), o.get("workflow_stage", ""),
    ])).lower()

    products = db.query(
        "SELECT product_code, product_name, category, solution_area, fit_keywords, description "
        "FROM productized_services WHERE status='Active'"
    )
    scored = []
    for p in products:
        keywords = [k.strip().lower() for k in (p.get("fit_keywords") or "").split(",") if k.strip()]
        hits = [kw for kw in keywords if kw in corpus]
        # Also score category/solution_area match
        cat_hit = (p.get("category") or "").lower() in corpus or \
                  (p.get("solution_area") or "").lower() in corpus
        score = len(hits) * 2 + (2 if cat_hit else 0)
        if score > 0:
            confidence = "High" if score >= 4 else ("Medium" if score >= 2 else "Low")
            scored.append({
                "product_code": p["product_code"],
                "product_name": p["product_name"],
                "category": p["category"],
                "confidence": confidence,
                "score": score,
                "match_reason": f"Matched: {', '.join(hits[:4])}" if hits else f"Category match: {p['category']}",
            })
    scored.sort(key=lambda x: x["score"], reverse=True)
    return jsonify({"ir_number": ir_number, "matches": scored[:3]})


@app.route("/api/ps/ir-tracking", methods=["POST"])
@login_required
def api_ps_ir_tracking_create():
    """Create or update an IR-product tracking record."""
    from datetime import datetime as _dt
    data = request.get_json(force=True)
    ir_number    = data.get("ir_number", "").strip()
    product_code = data.get("product_code", "").strip()
    if not ir_number or not product_code:
        abort(400)
    db.execute("""
        INSERT INTO productized_service_ir_tracking
            (ir_number, product_code, identified_date, notes, updated_at)
        VALUES (?,?,datetime('now'),?,datetime('now'))
        ON CONFLICT(ir_number, product_code) DO UPDATE SET
            notes      = excluded.notes,
            updated_at = excluded.updated_at
    """, (ir_number, product_code, data.get("notes")))
    row = db.query(
        "SELECT * FROM productized_service_ir_tracking WHERE ir_number=? AND product_code=?",
        (ir_number, product_code)
    )
    return jsonify({"ok": True, "id": row[0]["id"] if row else None})


@app.route("/api/ps/ir-tracking/<ir_number>", methods=["GET"])
@login_required
def api_ps_ir_tracking_get(ir_number):
    """Get all product tracking records for an IR."""
    rows = db.query("""
        SELECT t.*, p.product_name, p.category, p.sharepoint_folder_url
        FROM productized_service_ir_tracking t
        LEFT JOIN productized_services p ON p.product_code = t.product_code
        WHERE t.ir_number=?
        ORDER BY t.identified_date DESC
    """, (ir_number,))
    return jsonify(rows)


@app.route("/api/ps/ir-tracking/all", methods=["GET"])
@login_required
def api_ps_ir_tracking_all():
    """Get all recent IR-product tracking records (last 90 days)."""
    rows = db.query("""
        SELECT t.*, p.product_name, p.category,
               f.opportunity, f.account, f.stage
        FROM productized_service_ir_tracking t
        LEFT JOIN productized_services p ON p.product_code = t.product_code
        LEFT JOIN funnel_opportunities f ON f.ir_number = t.ir_number
        WHERE t.created_at >= datetime('now', '-90 days')
        ORDER BY t.updated_at DESC
        LIMIT 50
    """)
    return jsonify(rows)


@app.route("/api/ps/ir-tracking/<int:tracking_id>", methods=["PATCH"])
@login_required
def api_ps_ir_tracking_update(tracking_id):
    """Update tracking fields for an IR-product record."""
    from datetime import datetime as _dt
    data = request.get_json(force=True)
    allowed = {"identified_date","proposal_created_date","proposal_sent_date",
               "closed_date","outcome","notes"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        abort(400)
    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [tracking_id]
    db.execute(
        f"UPDATE productized_service_ir_tracking SET {sets}, updated_at=datetime('now') WHERE id=?",
        vals
    )
    return jsonify({"ok": True})


# === END PRODUCTIZED SERVICES QUOTING ROUTES ===


# ================================================================== #
# Power Automate — Create Notable                                       #
# ================================================================== #

@app.route("/api/create-notable", methods=["POST"])
@login_required
def api_create_notable():
    """Proxy the Notable text to the Power Automate HTTP trigger.

    Expected JSON body:
      { "text": "...", "ir_number": "R-XXXXXXXX", "opportunity": "..." }

    The trigger URL (with SAS signature) is kept server-side so it is
    never exposed in browser JavaScript.
    """
    import urllib.request as _urlreq
    import urllib.error   as _urlerr
    import ssl            as _ssl

    data = request.get_json(force=True) or {}
    text             = (data.get("text") or "").strip()
    ir_number        = (data.get("ir_number") or "").strip()
    opportunity      = (data.get("opportunity") or "").strip()
    opportunity_ref  = (data.get("opportunity_ref") or "").strip()

    # Fetch opportunity_ref from DB if not supplied by client
    if ir_number and not opportunity_ref:
        rows = db.query("SELECT opportunity_ref FROM funnel_opportunities WHERE ir_number=?", (ir_number,))
        if rows:
            opportunity_ref = rows[0]["opportunity_ref"] or ""

    if not text:
        return jsonify({"ok": False, "error": "text is required"}), 400

    trigger_url = POWER_AUTOMATE_NOTABLE_URL
    if not trigger_url or "PASTE_YOUR" in trigger_url:
        return jsonify({
            "ok": False,
            "error": "Power Automate trigger URL not configured — set POWER_AUTOMATE_NOTABLE_URL in app.py"
        }), 503

    payload = json.dumps({
        "text":            text,
        "ir_number":       ir_number,
        "opportunity_ref": opportunity_ref,   # OP-XXXXXX — used by Salesforce filter
        "opportunity":     opportunity,
        "timestamp":       datetime.utcnow().isoformat() + "Z",
    }).encode("utf-8")

    try:
        req = _urlreq.Request(
            trigger_url,
            data    = payload,
            headers = {"Content-Type": "application/json"},
            method  = "POST",
        )
        # Bypass SSL verification — needed when a corporate proxy intercepts TLS
        _ctx = _ssl.create_default_context()
        _ctx.check_hostname = False
        _ctx.verify_mode    = _ssl.CERT_NONE
        with _urlreq.urlopen(req, timeout=15, context=_ctx) as resp:
            status = resp.status
        return jsonify({"ok": True, "pa_status": status})
    except _urlerr.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:400]
        if e.code in (401, 403):
            return jsonify({
                "ok": False,
                "error": (
                    "Power Automate returned 401 — the flow trigger requires authentication. "
                    "In Power Automate, open the HTTP trigger step → change "
                    "'Who can trigger the flow?' to 'Anyone' → Save."
                )
            }), 502
        return jsonify({"ok": False, "error": f"Power Automate HTTP {e.code}: {body}"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502


# ================================================================== #
# Entry point                                                          #
# ================================================================== #

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    print(f"[app] Starting Flask on http://localhost:{port}")
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
