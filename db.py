"""
db.py — Database Layer (SQLite)
================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
This module owns the entire data layer for the dashboard. It handles:
  - Database connection management (WAL mode, foreign keys)
  - Schema creation and incremental migrations (ALTER TABLE guards)
  - Seed data insertion for a fresh database
  - All CRUD helper functions used by app.py

DATABASE FILE
-------------
  data/dashboard.db  — SQLite 3 file, WAL journal mode for concurrency.
  The path is relative to this file's directory so the app works regardless
  of the working directory the process was launched from.

SCHEMA SUMMARY
--------------
  funnel_opportunities
    Core pipeline table. One row per SC&E engagement/IR. Tracks:
    - Salesforce metadata   : sf_opportunity_name, sf_stage, perm_revenue, etc.
    - WWT workflow stage    : solution_stage (see WORKFLOW_STAGES below)
    - Deal attributes       : contract_vehicle, near_offshore, close_date, etc.
    - Claude-generated text : ir_comment, notables, ae_email (stored drafts)
    - Timestamps            : created_at, updated_at (auto-managed)

  users
    Application login credentials. Passwords are stored as bcrypt hashes.
    Role field supports future RBAC expansion ("admin" | "viewer").

  service_catalog
    WWT Master Service Catalog items imported from the official Excel export.
    Fields mirror the catalog spreadsheet: category, sub_category, offering,
    sku, list_price, delivery_type, etc.

  service_catalog_meta
    Key-value store for catalog-level metadata (last import date, version).

WORKFLOW STAGES (solution_stage values)
-----------------------------------------
  Intake phase   : Intake → Requirements Gathering → Requirements Lockdown
  Proposal phase : Proposal Development → … → Client Accepted
  SoW phase      : SoW Draft in Progress → … → SoW Accepted
  Close phase    : Preliminary Win → Closed-Won / Closed-Not Won

MIGRATIONS
----------
  All schema changes after initial creation are applied via _migrate() which
  is called inside init_db(). Each migration wraps ALTER TABLE in a try/except
  so re-running init_db() on an existing database is always safe (idempotent).

USAGE (from app.py or other modules)
--------------------------------------
  import db
  db.init_db()                          # call once at startup
  conn = db.get_connection()            # get a WAL-enabled connection
  rows = db.get_opportunities(conn)     # returns list of sqlite3.Row
  db.upsert_opportunity(conn, data)     # insert or update a deal
"""

import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "dashboard.db")

# ------------------------------------------------------------------ #
# WWT Workflow stages (ordered)                                        #
# ------------------------------------------------------------------ #
WORKFLOW_STAGES = [
    # Intake
    "Intake",
    "Requirements Gathering",
    "Requirements Lockdown",
    # Proposal
    "Proposal Development",
    "Proposal Solution Lockdown",
    "Internal Review",
    "Deals Review Complete",
    "Proposal Delivery",
    "Pending Client Presentation",
    "Revisions in Progress",
    "Client Accepted",
    # SoW
    "SoW Draft in Progress",
    "Solution Lockdown",
    "SoW Internal Review",
    "Estimate Created",
    "SoW Created",
    "RLDR Complete",
    "SLDR Complete",
    "SoW Submitted",
    "SoW Accepted",
    # Close
    "Preliminary Win",
    "Closed-Won",
    "Closed-Not Won",
    "Non-Solution Pursuit",
]

# Definitive workflow_stage → pipeline stage mapping (used by PATCH endpoint)
WORKFLOW_TO_STAGE = {
    "Intake":                      "Intake",
    "Requirements Gathering":      "Qualification",
    "Requirements Lockdown":       "Qualification",
    "Proposal Development":        "SoW Draft",
    "Proposal Solution Lockdown":  "SoW Draft",
    "Internal Review":             "SoW Draft",
    "Deals Review Complete":       "SoW Draft",
    "Proposal Delivery":           "SoW Draft",
    "Pending Client Presentation": "SoW Draft",
    "Revisions in Progress":       "Negotiation",
    "Client Accepted":             "Negotiation",
    "SoW Draft in Progress":       "SoW Draft",
    "Solution Lockdown":           "SoW Draft",
    "SoW Internal Review":         "SoW Draft",
    "Estimate Created":            "SoW Draft",
    "SoW Created":                 "SoW Draft",
    "RLDR Complete":               "SoW Draft",
    "SLDR Complete":               "SoW Draft",
    "SoW Submitted":               "SoW Draft",
    "SoW Accepted":                "Negotiation",
    "Preliminary Win":             "Negotiation",
    "Closed-Won":                  "Won",
    "Closed-Not Won":              "Lost",
    "Non-Solution Pursuit":        "Lost",
}

# Salesforce opportunity stages
SF_STAGES = ["Discover", "Pursuit", "Stretch", "Upside Commit", "Commit", "Closed Won", "Closed-Not Won"]

# Dashboard pipeline stages (display grouping)
PIPELINE_STAGES = ["Intake", "Qualification", "Proposal", "SoW Draft", "Negotiation", "Won", "Lost"]


def get_connection():
    """Return a SQLite connection with row factory."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Create all tables if they don't exist, run migrations, then seed sample data."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_connection()
    c = conn.cursor()

    # ------------------------------------------------------------------ #
    # 1. FUNNEL DASHBOARD                                                  #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS funnel_opportunities (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,

            -- Identifiers
            opportunity_ref     TEXT,                   -- OP-nnnnnn (WWT internal ref)
            ir_number           TEXT UNIQUE,            -- R-nnnnnnnn (Salesforce IR)
            src_type            TEXT,                   -- Salesforce RecordTypeId

            -- Names
            opportunity         TEXT NOT NULL,
            account             TEXT,

            -- Stages
            stage               TEXT CHECK(stage IN (
                                    'Intake','Qualification','Proposal',
                                    'SoW Draft','Negotiation','Won','Lost')),
            sf_stage            TEXT CHECK(sf_stage IN (
                                    'Discover','Pursuit','Stretch',
                                    'Upside Commit','Commit',
                                    'Closed Won','Closed-Not Won',NULL)),
            workflow_stage      TEXT,                   -- WWT detailed workflow sub-stage

            -- Financials
            value_usd           REAL DEFAULT 0,         -- Revenue / contract value
            gp                  REAL DEFAULT 0,         -- Gross Profit dollars

            -- Dates
            close_date          TEXT,
            sow_commitment_date TEXT,                   -- Committed SoW delivery date

            -- People & Area
            sa_owner            TEXT,
            solution_area       TEXT,

            -- Next steps / blockers (stored as newline-separated text)
            blockers            TEXT DEFAULT '',
            out_of_process      TEXT DEFAULT '',
            next_steps          TEXT DEFAULT '',

            -- Metadata
            created_at          TEXT DEFAULT (datetime('now')),
            updated_at          TEXT DEFAULT (datetime('now'))
        )
    """)

    # ------------------------------------------------------------------ #
    # 2. SOLUTION PROGRESS                                                 #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS solution_progress (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ir_number   TEXT,
            milestone   TEXT NOT NULL,
            status      TEXT CHECK(status IN (
                            'Not Started','In Progress','Blocked','Complete')),
            owner       TEXT,
            due_date    TEXT,
            notes       TEXT,
            pct_done    INTEGER DEFAULT 0,
            updated_at  TEXT DEFAULT (datetime('now'))
        )
    """)

    # ------------------------------------------------------------------ #
    # 3. SERVICE CATALOG                                                   #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS service_catalog (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,

            -- Identity
            catalog_id              TEXT UNIQUE,        -- SKU e.g. WWT-SC-NET-001
            service_name            TEXT NOT NULL,
            version                 TEXT DEFAULT '1.0',
            expiry_date             TEXT,               -- YYYY-MM-DD, null = no expiry

            -- Classification
            solution_area           TEXT,               -- Networking, Security, Cloud, etc.
            technology_stack        TEXT,               -- Cisco, Fortinet, Microsoft, etc.
            partner_vendor          TEXT,               -- OEM partner name
            wwt_skill               TEXT,               -- Required WWT delivery skill/role
            complexity              TEXT DEFAULT 'Catalog',  -- Always 'Catalog' for SC items

            -- Delivery
            delivery_type           TEXT CHECK(delivery_type IN (
                                        'Onsite','Remote','Hybrid')),
            billing_type            TEXT CHECK(billing_type IN (
                                        'Fixed-Fee','T&M','Subscription','ORCA')),
            duration_days           INTEGER,
            devices_per_day         INTEGER DEFAULT 4,  -- On-site: max devices/day/site
            hours_per_device        REAL    DEFAULT 4,  -- Hybrid: remote config hrs/device
            hours_per_site          REAL    DEFAULT 4,  -- Hybrid: remote config hrs/site

            -- Pricing — US (USD)
            list_price_usd          REAL DEFAULT 0,     -- Published list price
            min_price_usd           REAL DEFAULT 100,   -- Absolute floor (guardrail: ≥$100)
            max_revenue_usd         REAL DEFAULT 50000, -- Catalog authority ceiling
            cost_partner_usd        REAL DEFAULT 0,     -- Partner/OEM cost
            cost_wwt_usd            REAL DEFAULT 0,     -- WWT internal delivery cost
            travel_buffer_pct       REAL DEFAULT 0,     -- Travel & expense buffer %
            gm_floor_pct            REAL DEFAULT 30,    -- Minimum gross margin %

            -- Pricing — Regional
            list_price_emea         REAL DEFAULT 0,
            list_price_apac         REAL DEFAULT 0,
            list_price_india        REAL DEFAULT 0,
            currency_emea           TEXT DEFAULT 'GBP',
            currency_apac           TEXT DEFAULT 'AUD',
            currency_india          TEXT DEFAULT 'INR',

            -- Eligibility flags
            public_sector_eligible  INTEGER DEFAULT 1,  -- Federal/SLED allowed
            cif_eligible            INTEGER DEFAULT 0,  -- CIF-funded allowed
            orca_eligible           INTEGER DEFAULT 1,  -- Bundle in ORCA allowed
            hardware_bundling       INTEGER DEFAULT 1,  -- Bundle with hardware allowed

            -- Catalog guardrail flags
            requires_contract_num   INTEGER DEFAULT 0,  -- Pub-sector: needs contract ID
            flag_delivery_time      INTEGER DEFAULT 1,  -- Must acknowledge delivery time
            skill_enforcement       INTEGER DEFAULT 1,  -- WWT skill must match stack

            -- Content
            description             TEXT,
            notes                   TEXT,

            -- Status
            active                  INTEGER DEFAULT 1,
            created_at              TEXT DEFAULT (datetime('now')),
            updated_at              TEXT DEFAULT (datetime('now'))
        )
    """)

    # ------------------------------------------------------------------ #
    # 5. SERVICE CATALOG — DELIVERY ROLES (normalised)                    #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS service_catalog_roles (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            catalog_id      TEXT NOT NULL,
            role_number     INTEGER,                -- 1-4
            role_title      TEXT,
            hours           TEXT,                   -- may be 'Fixed-8' or a number
            burden_rate     REAL,
            job_code        TEXT,
            cost_center     TEXT,
            FOREIGN KEY(catalog_id) REFERENCES service_catalog(catalog_id)
        )
    """)

    # ------------------------------------------------------------------ #
    # 6. SERVICE CATALOG — EMEA RATE CARDS                                #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS service_catalog_emea_rates (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            catalog_id              TEXT NOT NULL,
            partner_name            TEXT,
            pricing_model           TEXT,
            service_type            TEXT,
            country                 TEXT,
            region                  TEXT,
            currency                TEXT,
            hour_rate               REAL,
            half_day_rate           REAL,
            full_day_rate           REAL,
            three_day_rate          REAL,
            five_day_rate           REAL,
            travel_expense_avg      REAL,
            ooh_uplift_evening_sat  REAL,
            ooh_uplift_night        REAL,
            ooh_uplift_sun_holiday  REAL,
            sla                     TEXT,
            coverage                TEXT,
            skill_availability      TEXT,
            pm_addon                REAL,
            pricing_strategy        TEXT,
            default_option          INTEGER DEFAULT 0,  -- 1 = Y
            effective_date          TEXT,
            expiry_date             TEXT,
            status                  TEXT,
            source_rate_card        TEXT,
            notes                   TEXT,
            FOREIGN KEY(catalog_id) REFERENCES service_catalog(catalog_id)
        )
    """)

    # ------------------------------------------------------------------ #
    # 7. ADMIN USERS                                                       #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS admin_users (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name          TEXT NOT NULL,
            last_name           TEXT NOT NULL,
            email_address       TEXT NOT NULL UNIQUE,
            date_access_given   TEXT NOT NULL,       -- ISO 8601 date
            date_access_revoked TEXT,                -- null = still active
            is_active           INTEGER DEFAULT 1,   -- 1=active, 0=revoked
            created_at          TEXT DEFAULT (datetime('now')),
            updated_at          TEXT DEFAULT (datetime('now'))
        )
    """)

    # ------------------------------------------------------------------ #
    # 4. OPPORTUNITY HISTORY (stage timeline & activity log)               #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS opportunity_history (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ir_number       TEXT NOT NULL,
            stage           TEXT,               -- Pipeline stage at time of entry
            workflow_stage  TEXT,               -- Workflow sub-stage at time of entry
            event_type      TEXT NOT NULL CHECK(event_type IN (
                                'stage_change','note','blocker','action','milestone')),
            title           TEXT NOT NULL,       -- Short headline
            detail          TEXT DEFAULT '',     -- Longer description / context
            source_skill    TEXT,               -- Which skill created this entry
            created_at      TEXT DEFAULT (datetime('now')),
            FOREIGN KEY(ir_number) REFERENCES funnel_opportunities(ir_number)
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_history_ir
        ON opportunity_history(ir_number, created_at DESC)
    """)

    # ------------------------------------------------------------------ #
    # 5. PRODUCTIZED SERVICES                                              #
    # ------------------------------------------------------------------ #
    c.execute("""
        CREATE TABLE IF NOT EXISTS productized_services (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            product_code    TEXT UNIQUE,
            product_name    TEXT NOT NULL,
            category        TEXT,
            status          TEXT CHECK(status IN (
                                'Active','Draft','Deprecated','Pending Approval')),
            version         TEXT DEFAULT '1.0',
            base_price      REAL DEFAULT 0,
            margin_pct      REAL DEFAULT 0,
            units_sold      INTEGER DEFAULT 0,
            last_sold_date  TEXT,
            description     TEXT,
            created_at      TEXT DEFAULT (datetime('now'))
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS productized_service_ir_tracking (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            ir_number             TEXT NOT NULL,
            product_code          TEXT NOT NULL,
            identified_date       TEXT DEFAULT (datetime('now')),
            proposal_created_date TEXT,
            proposal_sent_date    TEXT,
            closed_date           TEXT,
            outcome               TEXT,
            notes                 TEXT,
            created_at            TEXT DEFAULT (datetime('now')),
            updated_at            TEXT DEFAULT (datetime('now')),
            UNIQUE(ir_number, product_code)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_ps_tracking_ir      ON productized_service_ir_tracking(ir_number)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ps_tracking_product  ON productized_service_ir_tracking(product_code)")

    conn.commit()

    # Run migrations for existing databases
    _migrate(conn)

    _seed_data(conn)
    conn.close()
    print(f"[db] Database initialised at {DB_PATH}")


# ------------------------------------------------------------------ #
# Migration — safely add new columns to existing tables               #
# ------------------------------------------------------------------ #

def _migrate(conn):
    """Safely add new columns to existing tables without data loss."""

    migrations = {
        "funnel_opportunities": [
            ("opportunity_ref",     "TEXT", None),
            ("src_type",            "TEXT", None),
            ("sf_stage",            "TEXT", None),
            ("workflow_stage",      "TEXT", None),
            ("gp",                  "REAL", "0"),
            ("sow_commitment_date", "TEXT", None),
            ("blockers",            "TEXT", "''"),
            ("out_of_process",      "TEXT", "''"),
            ("next_steps",          "TEXT", "''"),
            # Hyperlinks
            ("sf_link",             "TEXT", None),  # Salesforce opportunity URL
            ("sq_link",             "TEXT", None),  # Salesforce quote / SQ URL
            ("sharepoint_link",     "TEXT", None),  # SharePoint engagement folder
            ("rtm_link",            "TEXT", None),  # Latest RTM document
            ("deals_link",          "TEXT", None),  # Deals review document
            ("solutions_link",      "TEXT", None),  # Solutions / design document
            ("ir_status",           "TEXT", None),  # Raw IR Status from Salesforce CSV (e.g. "Closed - Won")
            ("ir_created_date",     "TEXT", None),  # Original opportunity creation date from Salesforce CSV
            ("internal_request_id", "TEXT", None),  # Salesforce Internal Request ID (e.g. a0LVs00000JubGT)
        ],
        "productized_service_quotes": [
            ("identified_date",     "TEXT", None),
            ("proposal_sent_date",  "TEXT", None),
            ("ir_identified_via",   "TEXT", None),
        ],
        "service_catalog": [
            ("version",                 "TEXT",    "'1.0'"),
            ("expiry_date",             "TEXT",    None),
            ("technology_stack",        "TEXT",    None),
            ("partner_vendor",          "TEXT",    None),
            ("wwt_skill",               "TEXT",    None),
            ("complexity",              "TEXT",    "'Catalog'"),
            ("delivery_type",           "TEXT",    None),
            ("billing_type",            "TEXT",    None),
            ("devices_per_day",         "INTEGER", "4"),
            ("hours_per_device",        "REAL",    "4"),
            ("hours_per_site",          "REAL",    "4"),
            ("list_price_usd",          "REAL",    "0"),
            ("min_price_usd",           "REAL",    "100"),
            ("max_revenue_usd",         "REAL",    "50000"),
            ("cost_partner_usd",        "REAL",    "0"),
            ("cost_wwt_usd",            "REAL",    "0"),
            ("travel_buffer_pct",       "REAL",    "0"),
            ("gm_floor_pct",            "REAL",    "30"),
            ("list_price_emea",         "REAL",    "0"),
            ("list_price_apac",         "REAL",    "0"),
            ("list_price_india",        "REAL",    "0"),
            ("currency_emea",           "TEXT",    "'GBP'"),
            ("currency_apac",           "TEXT",    "'AUD'"),
            ("currency_india",          "TEXT",    "'INR'"),
            ("public_sector_eligible",  "INTEGER", "1"),
            ("cif_eligible",            "INTEGER", "0"),
            ("orca_eligible",           "INTEGER", "1"),
            ("hardware_bundling",       "INTEGER", "1"),
            ("requires_contract_num",   "INTEGER", "0"),
            ("flag_delivery_time",      "INTEGER", "1"),
            ("skill_enforcement",       "INTEGER", "1"),
            ("notes",                   "TEXT",    None),
            ("updated_at",              "TEXT",    None),
            # New columns from real catalog file
            ("catalog_section",         "TEXT",    None),
            ("delivery_org",            "TEXT",    None),
            ("wwt_entity",              "TEXT",    None),
            ("total_cost_usd",          "REAL",    "0"),
            ("description_link",        "TEXT",    None),
            ("effective_date",          "TEXT",    None),
            ("expiry_alert",            "TEXT",    None),
            ("delivery_contact",        "TEXT",    None),
            ("partner_quote_validity",  "TEXT",    None),
            ("catalog_status",          "TEXT",    "'Active'"),
            ("region",                  "TEXT",    "'US'"),
            ("location",                "TEXT",    None),
        ],
    }

    for table, columns in migrations.items():
        existing = {
            row[1]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_type, default in columns:
            if col_name not in existing:
                ddl = f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}"
                if default is not None:
                    ddl += f" DEFAULT {default}"
                conn.execute(ddl)
                print(f"[db] Migration: added {table}.{col_name}")

    conn.commit()


# ------------------------------------------------------------------ #
# Seed data                                                            #
# ------------------------------------------------------------------ #

def _seed_data(conn):
    """Insert sample rows if tables are empty."""
    c = conn.cursor()

    # ---- Funnel Opportunities ----------------------------------------- #
    if c.execute("SELECT COUNT(*) FROM funnel_opportunities").fetchone()[0] == 0:
        rows = [
            # columns: opportunity_ref, ir_number, opportunity, account,
            #          stage, sf_stage, workflow_stage,
            #          value_usd, gp, close_date, sow_commitment_date,
            #          sa_owner, solution_area, src_type,
            #          blockers, out_of_process, next_steps,
            #          sf_link, sq_link, sharepoint_link, rtm_link, deals_link, solutions_link

            # ── Intake phase ──────────────────────────────────────────────
            ('OP-000001', 'R-01012001', 'MBTA - Network Modernization', 'Massachusetts Bay TA',
             'Intake', 'Discover', 'Intake',
             180000, 63000, '2026-07-31', None,
             'Avinash Gautam', 'Networking', 'IR',
             '', '', 'Assign IR\nSchedule discovery kickoff',
             'https://wwt.lightning.force.com/lightning/r/R-01012001',
             None, None, None, None, None),

            ('OP-000002', 'R-01012002', 'LADWP - OT Security Assessment', 'LA Dept of Water & Power',
             'Intake', 'Discover', 'Requirements Gathering',
             95000, 33250, '2026-06-30', None,
             'Avinash Gautam', 'Security', 'IR',
             'Contract vehicle TBD',
             'Near/offshore not confirmed with AE',
             'Schedule discovery call\nConfirm contract vehicle with AE',
             'https://wwt.lightning.force.com/lightning/r/R-01012002',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/LADWP',
             None, None, None),

            ('OP-000003', 'R-00988030', 'Stl CC - Fortinet Services', 'St. Louis CC',
             'Intake', 'Discover', 'Requirements Lockdown',
             62000, 21700, '2026-04-30', None,
             'Avinash Gautam', 'Security', 'IR',
             '', '', 'Lock requirements and move to proposal',
             'https://wwt.lightning.force.com/lightning/r/R-00988030',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/StlCC-Fortinet',
             None, None, None),

            # ── Proposal phase ────────────────────────────────────────────
            ('OP-000004', 'R-01012003', 'NYC Parks - Wireless Refresh', 'NYC Parks',
             'Proposal', 'Pursuit', 'Proposal Development',
             120000, 42000, '2026-06-15', None,
             'Avinash Gautam', 'Networking', 'IR',
             '', 'Confirm near/offshore with AE',
             'Finalize wireless design\nPresent proposal to client',
             'https://wwt.lightning.force.com/lightning/r/R-01012003',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/NYCParks-Wireless',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/NYCParks-Wireless/RTM_v1.pdf',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/NYCParks-Wireless/Design_v1.pptx'),

            ('OP-000005', 'R-01012004', 'Metro Transit - SD-WAN Rollout', 'Metro Transit Authority',
             'Proposal', 'Pursuit', 'Internal Review',
             210000, 73500, '2026-07-01', None,
             'Avinash Gautam', 'Networking', 'IR',
             '', '', 'Complete internal review\nSchedule Deals Review',
             'https://wwt.lightning.force.com/lightning/r/R-01012004',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/MetroTransit-SDWAN',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/MetroTransit-SDWAN/RTM_v2.pdf',
             None, None),

            ('OP-000006', 'R-01012005', 'Port Authority - Zero Trust Pilot', 'Port Authority of NY/NJ',
             'Proposal', 'Stretch', 'Deals Review Complete',
             310000, 108500, '2026-05-31', None,
             'Avinash Gautam', 'Security', 'IR',
             'Customer requesting shorter timeline',
             '',
             'Schedule Deals Review presentation\nConfirm pilot scope with customer',
             'https://wwt.lightning.force.com/lightning/r/R-01012005',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-ZeroTrust',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-ZeroTrust/RTM_v1.pdf',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-ZeroTrust/DealsReview.docx',
             None),

            # ── SoW phase ─────────────────────────────────────────────────
            ('OP-000007', 'R-00784572', 'JFK Terminal 6 - B&G Electric', 'PANYNJ',
             'SoW Draft', 'Pursuit', 'SoW Draft in Progress',
             285000, 99750, '2026-05-30', '2026-04-25',
             'Avinash Gautam', 'Networking', 'IR',
             'Awaiting B&G legal redlines',
             'Confirm near/offshore with AE',
             'Complete SoW redlines\nSchedule Deals Review\nSubmit for RLDR',
             'https://wwt.lightning.force.com/lightning/r/R-00784572',
             'https://wwt.lightning.force.com/lightning/r/SQ-00784572',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/JFKT6-BnG',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/JFKT6-BnG/RTM_v3.pdf',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/JFKT6-BnG/DealsReview_v2.docx',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/JFKT6-BnG/SoW_v4.docx'),

            ('OP-000008', 'R-01012006', 'Chicago CTA - Data Center Refresh', 'Chicago Transit Authority',
             'SoW Draft', 'Upside Commit', 'SoW Internal Review',
             425000, 148750, '2026-05-15', '2026-04-18',
             'Avinash Gautam', 'Data Center', 'IR',
             '', '',
             'Resolve review comments\nPrepare RLDR package',
             'https://wwt.lightning.force.com/lightning/r/R-01012006',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012006',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/ChicagoCTA-DC',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/ChicagoCTA-DC/RTM_v2.pdf',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/ChicagoCTA-DC/SoW_v2.docx'),

            ('OP-000009', 'R-01012007', 'State of Illinois - Cloud Migration', 'State of Illinois',
             'SoW Draft', 'Commit', 'RLDR Complete',
             330000, 115500, '2026-04-30', '2026-04-10',
             'Avinash Gautam', 'Cloud', 'IR',
             '', '',
             'Submit for SLDR\nCoordinate with delivery team',
             'https://wwt.lightning.force.com/lightning/r/R-01012007',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012007',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/Illinois-Cloud',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/Illinois-Cloud/RTM_v2.pdf',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/Illinois-Cloud/DealsReview.docx',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/Illinois-Cloud/SoW_v3.docx'),

            ('OP-000010', 'R-01012008', 'SEPTA - Collaboration Refresh', 'SE PA Transit Authority',
             'SoW Draft', 'Commit', 'SoW Submitted',
             155000, 54250, '2026-04-25', '2026-04-08',
             'Avinash Gautam', 'Collaboration', 'IR',
             '', '',
             'Awaiting customer SoW acceptance',
             'https://wwt.lightning.force.com/lightning/r/R-01012008',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012008',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/SEPTA-Collab',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/SEPTA-Collab/DealsReview.docx',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/SEPTA-Collab/SoW_FINAL.docx'),

            # ── Close phase ───────────────────────────────────────────────
            ('OP-000011', 'R-01012009', 'DoD SLED - Zero Trust Implementation', 'DoD SLED',
             'Negotiation', 'Commit', 'SoW Accepted',
             450000, 157500, '2026-05-15', '2026-03-30',
             'Avinash Gautam', 'Security', 'IR',
             'Pending final CO approval',
             '',
             'Track CO approval\nInitiate WIN on approval',
             'https://wwt.lightning.force.com/lightning/r/R-01012009',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012009',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/DoD-ZeroTrust',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/DoD-ZeroTrust/RTM_FINAL.pdf',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/DoD-ZeroTrust/DealsReview_FINAL.docx',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/DoD-ZeroTrust/SoW_ACCEPTED.docx'),

            ('OP-000012', 'R-01012010', 'PANYNJ - Preliminary Win', 'PANYNJ',
             'Negotiation', 'Commit', 'Preliminary Win',
             198000, 69300, '2026-04-30', '2026-04-01',
             'Avinash Gautam', 'Networking', 'IR',
             '', '',
             'Collect signed SoW and PO\nProcess WIN in Salesforce',
             'https://wwt.lightning.force.com/lightning/r/R-01012010',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012010',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-PrelimWin',
             None,
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-PrelimWin/SoW_SIGNED.docx'),

            # ── Won / Lost ────────────────────────────────────────────────
            ('OP-000013', 'R-01012011', 'Ohio DOT - SD-WAN Phase 2', 'Ohio DOT',
             'Won', 'Closed Won', 'Closed-Won',
             275000, 96250, '2026-03-15', '2026-02-20',
             'Avinash Gautam', 'Networking', 'IR',
             '', '', '',
             'https://wwt.lightning.force.com/lightning/r/R-01012011',
             'https://wwt.lightning.force.com/lightning/r/SQ-01012011',
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/OhioDOT-SDWAN',
             None, None, None),

            ('OP-000014', 'R-01012012', 'PANYNJ - Data Center Audit', 'PANYNJ',
             'Lost', 'Closed-Not Won', 'Closed-Not Won',
             210000, 0, '2026-02-28', None,
             'Avinash Gautam', 'Data Center', 'IR',
             '', '', '',
             'https://wwt.lightning.force.com/lightning/r/R-01012012',
             None,
             'https://wwt.sharepoint.com/sites/engagement-services/SLED/PANYNJ-DCAudit',
             None, None, None),
        ]
        c.executemany("""
            INSERT INTO funnel_opportunities (
                opportunity_ref, ir_number, opportunity, account,
                stage, sf_stage, workflow_stage,
                value_usd, gp, close_date, sow_commitment_date,
                sa_owner, solution_area, src_type,
                blockers, out_of_process, next_steps,
                sf_link, sq_link, sharepoint_link, rtm_link, deals_link, solutions_link
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, rows)

    # ---- Solution Progress -------------------------------------------- #
    if c.execute("SELECT COUNT(*) FROM solution_progress").fetchone()[0] == 0:
        rows = [
            ('R-00784572','Requirements Gathering','Complete','Avinash Gautam','2026-01-15','Completed with client sign-off',100),
            ('R-00784572','SoW Drafting','In Progress','Avinash Gautam','2026-04-20','Awaiting legal review',65),
            ('R-00784572','Pricing & Quote','In Progress','Avinash Gautam','2026-04-25','BOM finalized',50),
            ('R-00784572','Deals Review','Not Started','Avinash Gautam','2026-05-01','Scheduled post-SoW',0),
            ('R-00988030','IR Intake & Assignment','Complete','Avinash Gautam','2026-03-10','Assigned to SA',100),
            ('R-00988030','Discovery Call','Complete','Avinash Gautam','2026-03-20','Notes logged',100),
            ('R-00988030','Proposal','In Progress','Avinash Gautam','2026-04-15','Draft v1 in review',40),
            ('R-00900112','Site Survey','Complete','Avinash Gautam','2026-02-28','Survey complete',100),
            ('R-00900112','Wireless Design','In Progress','Avinash Gautam','2026-04-30','Heatmap pending',70),
            ('R-00900112','SoW Drafting','Not Started','Avinash Gautam','2026-05-15','Pending design',0),
        ]
        c.executemany("""
            INSERT INTO solution_progress
                (ir_number,milestone,status,owner,due_date,notes,pct_done)
            VALUES (?,?,?,?,?,?,?)
        """, rows)

    # ---- Service Catalog ---------------------------------------------- #
    if c.execute("SELECT COUNT(*) FROM service_catalog").fetchone()[0] == 0:
        # columns: catalog_id, service_name, version, solution_area, technology_stack,
        #          partner_vendor, wwt_skill, delivery_type, billing_type,
        #          duration_days, devices_per_day, hours_per_device, hours_per_site,
        #          list_price_usd, min_price_usd, max_revenue_usd,
        #          cost_partner_usd, cost_wwt_usd, travel_buffer_pct, gm_floor_pct,
        #          list_price_emea, list_price_apac, list_price_india,
        #          public_sector_eligible, cif_eligible, orca_eligible, hardware_bundling,
        #          requires_contract_num, flag_delivery_time, skill_enforcement,
        #          description, active
        rows = [
            # Networking
            ('WWT-SC-NET-001','Switch Stack & Config — Up to 4 Devices','1.2',
             'Networking','Cisco','Cisco','Network Engineer',
             'Onsite','Fixed-Fee', 1, 4, None, None,
             4500, 100, 50000, 1800, 900, 10, 35,
             3600, 6750, None,
             1, 0, 1, 1, 0, 1, 1,
             'Rack, stack, and configure up to 4 Cisco switches per site per day.', 1),

            ('WWT-SC-NET-002','Switch Stack & Config — 5–8 Devices','1.2',
             'Networking','Cisco','Cisco','Network Engineer',
             'Onsite','Fixed-Fee', 2, 4, None, None,
             9000, 100, 50000, 3600, 1800, 10, 35,
             7200, 13500, None,
             1, 0, 1, 1, 0, 1, 1,
             'Rack, stack, and configure 5–8 Cisco switches (2 units = 2 days on-site).', 1),

            ('WWT-SC-NET-003','SD-WAN Remote Config (per device)','2.0',
             'Networking','Cisco','Cisco','SD-WAN Specialist',
             'Remote','Fixed-Fee', None, None, 4, 4,
             1200, 100, 50000, 480, 240, 0, 40,
             960, 1800, None,
             1, 0, 1, 1, 0, 1, 1,
             'Remote provisioning and configuration of one SD-WAN edge device. '
             'Includes template push, policy validation, and handoff call.', 1),

            ('WWT-SC-NET-004','SD-WAN Hybrid Deploy (per site)','2.0',
             'Networking','Cisco','Cisco','SD-WAN Specialist',
             'Hybrid','Fixed-Fee', 1, 4, 4, 4,
             3500, 100, 50000, 1400, 700, 15, 38,
             2800, 5250, None,
             1, 0, 1, 1, 0, 1, 1,
             'Hybrid SD-WAN deployment per site: remote pre-staging + on-site cutover. '
             'Hours formula: (devices×4) + (sites×4).', 1),

            # Security
            ('WWT-SC-SEC-001','Fortinet NGFW Install & Config — 1 HA Pair','2.1',
             'Security','Fortinet','Fortinet','Security Engineer',
             'Onsite','Fixed-Fee', 2, 4, None, None,
             12000, 100, 50000, 4800, 2400, 12, 35,
             9600, 18000, None,
             1, 0, 1, 1, 0, 1, 1,
             'On-site rack, stack, and FortiGate HA pair configuration including '
             'policy migration and validation testing.', 1),

            ('WWT-SC-SEC-002','Fortinet NGFW Remote Config (standalone)','2.1',
             'Security','Fortinet','Fortinet','Security Engineer',
             'Remote','Fixed-Fee', None, None, None, None,
             6500, 100, 50000, 2600, 1300, 0, 38,
             5200, 9750, None,
             1, 0, 1, 1, 0, 1, 1,
             'Remote configuration of a standalone FortiGate. '
             'Includes policy baseline, VPN setup, and handoff documentation.', 1),

            ('WWT-SC-SEC-003','Zero Trust Readiness Assessment','1.3',
             'Security','Multi-vendor',None,'Security Architect',
             'Remote','Fixed-Fee', 5, None, None, None,
             18000, 100, 50000, 0, 9000, 0, 50,
             14400, 27000, None,
             1, 0, 1, 1, 0, 1, 1,
             'Remote assessment of current-state security posture mapped to NIST '
             'Zero Trust framework. Deliverable: findings report + roadmap.', 1),

            # Cloud
            ('WWT-SC-CLD-001','Cloud Readiness Assessment','3.0',
             'Cloud','Multi-vendor',None,'Cloud Architect',
             'Remote','Fixed-Fee', 5, None, None, None,
             9500, 100, 50000, 0, 4750, 0, 50,
             7600, 14250, None,
             1, 0, 1, 1, 0, 1, 1,
             'AWS/Azure/GCP multi-cloud readiness scoring and 90-day migration roadmap. '
             'Remote-only delivery.', 1),

            ('WWT-SC-CLD-002','Azure VM Migration — per 10 workloads','1.0',
             'Cloud','Microsoft','Microsoft','Cloud Engineer',
             'Remote','T&M', None, None, None, None,
             15000, 100, 50000, 6000, 3000, 0, 40,
             12000, 22500, None,
             1, 1, 1, 1, 0, 1, 1,
             'Lift-and-shift or re-platform of up to 10 workloads to Azure. '
             'Quoted per 10-workload block; max 3 blocks (30 workloads) within catalog authority.', 1),

            # Data Center
            ('WWT-SC-DC-001','Server Rack & Stack — Up to 4 Units','1.1',
             'Data Center','Multi-vendor',None,'Data Center Engineer',
             'Onsite','Fixed-Fee', 1, 4, None, None,
             3800, 100, 50000, 1520, 760, 8, 35,
             3040, 5700, None,
             1, 0, 1, 1, 0, 1, 1,
             'Physical rack, stack, cable, and label up to 4 x 1U servers per day per site.', 1),

            # Collaboration
            ('WWT-SC-COL-001','Cisco Webex Room Kit Config (per unit)','1.2',
             'Collaboration','Cisco','Cisco','Collaboration Engineer',
             'Onsite','Fixed-Fee', None, 4, None, None,
             1800, 100, 50000, 720, 360, 5, 38,
             1440, 2700, None,
             1, 0, 1, 1, 0, 1, 1,
             'Physical installation and configuration of one Cisco Webex Room Kit. '
             'Max 4 units per day per site.', 1),
        ]
        c.executemany("""
            INSERT INTO service_catalog (
                catalog_id, service_name, version,
                solution_area, technology_stack, partner_vendor, wwt_skill,
                delivery_type, billing_type,
                duration_days, devices_per_day, hours_per_device, hours_per_site,
                list_price_usd, min_price_usd, max_revenue_usd,
                cost_partner_usd, cost_wwt_usd, travel_buffer_pct, gm_floor_pct,
                list_price_emea, list_price_apac, list_price_india,
                public_sector_eligible, cif_eligible, orca_eligible, hardware_bundling,
                requires_contract_num, flag_delivery_time, skill_enforcement,
                description, active
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, rows)

    # ---- Admin Users -------------------------------------------------- #
    if c.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] == 0:
        rows = [
            ('Avinash', 'Gautam', 'avinash.gautam@wwt.com', '2026-04-06', None, 1),
        ]
        c.executemany("""
            INSERT INTO admin_users
                (first_name, last_name, email_address,
                 date_access_given, date_access_revoked, is_active)
            VALUES (?,?,?,?,?,?)
        """, rows)

    # ---- Productized Services ----------------------------------------- #
    # Real products sourced from SharePoint: engagement-services/Reference/Solutions Products
    ps_rows = [
        (
            'PS-WIRELESS-SURVEY', 'Wireless Surveys', 'Network', 'Active', '2.0',
            0, 42, 0, None,
            'Predictive and hybrid wireless site surveys — delivers validated RF design and coverage report.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Network/Wireless%20Surveys',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Network/Wireless%20Surveys/Wireless%20Surveys%20Product%20Calculator%2020251202%20-%20Global%20Resources.xlsm',
            None, 'wireless,wifi,rf,survey,access point,wlan,site survey,802.11', 'Network', 'Cisco,Ekahau',
        ),
        (
            'PS-SDWAN-IMPL', 'SD-WAN Cisco Implementation', 'Network', 'Active', '1.0',
            0, 40, 0, None,
            'End-to-end Cisco SD-WAN design and implementation — from HLD through cutover.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Network/SD-WAN%20Cisco%20Implementation',
            None,
            None, 'sdwan,sd-wan,wan,cisco,viptela,meraki,routing,network modernization,branch', 'Network', 'Cisco',
        ),
        (
            'PS-CUCM-UPGRADE', 'OnPrem CUCM Upgrade', 'Collaboration', 'Active', '1.0',
            0, 45, 0, None,
            'Cisco CUCM upgrade — planning, design, cutover (up to 4 clusters), and day-one support.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Unified%20Communications/OnPrem%20Upgrade',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Unified%20Communications/OnPrem%20Upgrade/OnPrem%20Upgrade%20Product%20Calculator%2020250918%20-%20USA%20Resources%20Only.xlsm',
            None, 'cucm,ucm,unified communications,voip,collaboration,cisco,phone,upgrade,telephony,uc,call manager', 'Collaboration', 'Cisco',
        ),
        (
            'PS-WEBEX-MT', 'Webex Calling Multi-Tenant', 'Collaboration', 'Active', '1.0',
            0, 42, 0, None,
            'Migration to Webex Calling multi-tenant cloud — number porting, cutover, and post-migration support.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Unified%20Communications/Webex%20Calling%20Multi-Tenant',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Unified%20Communications/Webex%20Calling%20Multi-Tenant/Webex%20Calling%20Multi-Tenant%20Product%20Calculator%20September%2020250918%20-%20USA%20Resources%20Only.xlsm',
            None, 'webex,webex calling,cloud calling,voip,collaboration,cisco,multi-tenant,cloud uc,calling', 'Collaboration', 'Cisco,Webex',
        ),
        (
            'PS-NLU-ASSESS', 'Natural Language Understanding Assessment', 'AI/ML', 'Active', '1.0',
            0, 45, 0, None,
            'Contact center NLU assessment — evaluates IVR/bot effectiveness and identifies AI optimization opportunities.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Contact%20Center',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Contact%20Center/Natural%20Language%20Understanding%20Assessment/Natural%20Language%20Understanding%20Assessment%20Product%20Calculator%2020250916%20-%20USA%20Resources%20Only.xlsm',
            None, 'nlu,nlp,ai,contact center,ivr,chatbot,virtual agent,ccai,nuance,google,conversational ai,bot', 'AI/ML', 'Google,Nuance',
        ),
        (
            'PS-ENDPOINT-MOD', 'Endpoint Modernization Assessment', 'Digital Workspace', 'Active', '1.0',
            0, 40, 0, None,
            'Assessment of endpoint estate — device lifecycle, management gaps, and modernization roadmap.',
            'https://wwt.sharepoint.com/sites/engagement-services/Reference/Solutions%20Products/Digital%20Workspace/Microsoft/Endpoint%20Modernization%20Assessment',
            None,
            None, 'endpoint,intune,mdm,sccm,microsoft,laptop,device,modernization,windows,euc,desktop,mem', 'Digital Workspace', 'Microsoft,Intune',
        ),
    ]
    c.executemany("""
        INSERT OR IGNORE INTO productized_services
            (product_code, product_name, category, status, version,
             base_price, margin_pct, units_sold, last_sold_date, description,
             sharepoint_folder_url, loe_excel_url, key_documents,
             fit_keywords, solution_area, tech_stack)
        VALUES (?,?,?,?,?, ?,?,?,?,?, ?,?,?, ?,?,?)
    """, ps_rows)

    # ---- Productized Service LOE Details ------------------------------ #
    # Seeded from Product Calculator data (SharePoint .xlsm files)
    # Guard: only seed if table is empty to prevent duplicates on re-init
    if c.execute("SELECT COUNT(*) FROM productized_service_loe_details").fetchone()[0] == 0:
        loe_rows = [
            # PS-CUCM-UPGRADE  (~7.4 weeks, $72k burden)
            ('PS-CUCM-UPGRADE', 'Discover',   'Project Manager',   8,  8, 16, 0, 'Kickoff, discovery sessions, RAID log'),
            ('PS-CUCM-UPGRADE', 'Plan',       'Project Manager',  16, 16, 24, 0, 'Project plan, schedule, MOP framework'),
            ('PS-CUCM-UPGRADE', 'Design',     'UC Engineer',      40, 40, 60, 0, 'HLD, LLD, ATP, MOP per cutover'),
            ('PS-CUCM-UPGRADE', 'Implement',  'UC Engineer',      80, 80,120, 0, 'Up to 4 cutovers (CUCM, Unity, Expressway, UCCX)'),
            ('PS-CUCM-UPGRADE', 'Implement',  'Project Manager',  24, 16, 32, 0, 'Go/No-Go calls, cutover coordination'),
            ('PS-CUCM-UPGRADE', 'Operate',    'UC Engineer',      16, 16, 24, 0, 'As-built documentation, handoff'),
            # PS-WEBEX-MT  (~13.6 weeks, $162k burden)
            ('PS-WEBEX-MT', 'Discover',   'Project Manager',   8,  8, 16, 0, 'Kickoff, site inventory, number porting discovery'),
            ('PS-WEBEX-MT', 'Plan',       'Project Manager',  24, 16, 32, 0, 'Migration plan, cutover schedule'),
            ('PS-WEBEX-MT', 'Design',     'UC Engineer',      48, 40, 64, 0, 'Webex Control Hub config, PSTN porting design'),
            ('PS-WEBEX-MT', 'Implement',  'UC Engineer',     120,100,160, 0, 'Tenant build, number porting, user migration, cutovers'),
            ('PS-WEBEX-MT', 'Implement',  'Project Manager',  32, 24, 40, 0, 'Cutover coordination, stakeholder comms'),
            ('PS-WEBEX-MT', 'Operate',    'UC Engineer',      16, 16, 24, 0, 'Post-migration support, as-built docs'),
            # PS-NLU-ASSESS  (~10.3 weeks, $60k burden)
            ('PS-NLU-ASSESS', 'Discover',   'AI/ML Engineer',  16, 16, 24, 0, 'Call recording analysis, IVR flow mapping'),
            ('PS-NLU-ASSESS', 'Discover',   'Project Manager',  8,  8, 16, 0, 'Kickoff, stakeholder interviews'),
            ('PS-NLU-ASSESS', 'Plan',       'AI/ML Engineer',  24, 24, 32, 0, 'NLU model benchmarking, dataset prep'),
            ('PS-NLU-ASSESS', 'Design',     'AI/ML Engineer',  40, 32, 48, 0, 'Intent taxonomy, entity extraction design'),
            ('PS-NLU-ASSESS', 'Implement',  'AI/ML Engineer',  40, 32, 56, 0, 'Pilot model training, accuracy testing'),
            ('PS-NLU-ASSESS', 'Operate',    'AI/ML Engineer',  16, 16, 24, 0, 'Findings report, optimization roadmap'),
            # PS-WIRELESS-SURVEY
            ('PS-WIRELESS-SURVEY', 'Discover',   'Network Engineer',  8,  4, 16, 0, 'Site walk, requirements gathering'),
            ('PS-WIRELESS-SURVEY', 'Design',     'Network Engineer', 16,  8, 24, 0, 'Predictive survey, AP placement, coverage maps'),
            ('PS-WIRELESS-SURVEY', 'Implement',  'Network Engineer', 16, 12, 24, 0, 'Hybrid/validation survey, heatmap deliverable'),
            ('PS-WIRELESS-SURVEY', 'Operate',    'Network Engineer',  8,  4, 12, 0, 'Final report, remediation recommendations'),
            # PS-SDWAN-IMPL
            ('PS-SDWAN-IMPL', 'Discover',   'Network Engineer', 16, 16, 24, 0, 'Existing WAN assessment, site inventory'),
            ('PS-SDWAN-IMPL', 'Plan',       'Project Manager',  16, 12, 20, 0, 'Project plan, migration sequence'),
            ('PS-SDWAN-IMPL', 'Design',     'Network Engineer', 40, 32, 56, 0, 'HLD, LLD, policy framework, vEdge/cEdge config'),
            ('PS-SDWAN-IMPL', 'Implement',  'Network Engineer', 80, 64,120, 0, 'Site cutovers, zero-touch provisioning'),
            ('PS-SDWAN-IMPL', 'Operate',    'Network Engineer', 16, 12, 24, 0, 'As-built docs, NOC handoff'),
            # PS-ENDPOINT-MOD
            ('PS-ENDPOINT-MOD', 'Discover',   'EUC Engineer',  16, 16, 24, 0, 'Endpoint inventory, management tool audit'),
            ('PS-ENDPOINT-MOD', 'Plan',       'Project Manager', 8,  8, 12, 0, 'Assessment scope, stakeholder alignment'),
            ('PS-ENDPOINT-MOD', 'Design',     'EUC Engineer',  32, 24, 40, 0, 'Gap analysis, Intune/MEM readiness assessment'),
            ('PS-ENDPOINT-MOD', 'Operate',    'EUC Engineer',  16, 12, 24, 0, 'Modernization roadmap report, exec presentation'),
        ]
        c.executemany("""
            INSERT INTO productized_service_loe_details
                (product_code, phase, role_title, hours_base, hours_min, hours_max, cost_rate, notes)
            VALUES (?,?,?,?,?,?,?,?)
        """, loe_rows)

    conn.commit()


# ------------------------------------------------------------------ #
# Query helpers                                                        #
# ------------------------------------------------------------------ #

def query(sql, params=()):
    conn = get_connection()
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def execute(sql, params=()):
    conn = get_connection()
    conn.execute(sql, params)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    init_db()
    print("Tables:", query("SELECT name FROM sqlite_master WHERE type='table'"))
    print("\nFunnel columns:")
    cols = query("PRAGMA table_info(funnel_opportunities)")
    for col in cols:
        print(f"  {col['cid']:2d}  {col['name']:<22} {col['type']}")
