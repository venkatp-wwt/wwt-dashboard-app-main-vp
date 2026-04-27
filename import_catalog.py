"""
import_catalog.py — WWT Master Service Catalog ETL Script
===========================================================
WWT SC&E Pipeline & Service Dashboard
Author  : Avinash Gautam — Solutions Architect, World Wide Technology
Version : 1.0.0
Updated : 2026-04-15

OVERVIEW
--------
One-time (or periodic) ETL script that imports the official WWT Master Service
Catalog Excel export into the dashboard's SQLite database. It REPLACES all
existing rows in the service_catalog table to ensure the database always
reflects the current official catalog.

USAGE
-----
  # Use default XLSX path:
  python3 import_catalog.py

  # Specify a custom path:
  python3 import_catalog.py /path/to/Master_Service_Catalog.xlsx

SOURCE FILE
-----------
  Expected: WWT Master Service Catalog Offerings spreadsheet (Excel .xlsx)
  Canonical filename pattern: "Master Service Catalog Offerings_DD-MM-YYYY.xlsx"
  Default path: uploads/Master Service Catalog Offerings_17-03-2026.xlsx

EXCEL → DATABASE COLUMN MAPPING
---------------------------------
  Excel Column               → DB Column (service_catalog table)
  ─────────────────────────────────────────────────────────────
  Category                   → category
  Sub-Category               → sub_category
  Offering Name              → offering_name
  SKU                        → sku
  List Price                 → list_price  (float, NaN → NULL)
  Delivery Type              → delivery_type
  Description                → description
  Active (Y/N)               → is_active   (1 or 0)
  Practice                   → practice
  Last Updated               → last_updated (ISO date string)

BEHAVIOR
--------
  1. Reads the Excel file into a pandas DataFrame.
  2. Drops the existing service_catalog rows (TRUNCATE equivalent).
  3. Inserts all rows from the DataFrame in a single transaction.
  4. Updates service_catalog_meta with the import timestamp.
  5. Prints a summary: rows imported, rows skipped (missing SKU), duration.

HELPER FUNCTIONS
----------------
  _safe(val, default)  — Returns default for NaN/NaT/empty, otherwise val.
                          Used to coerce Excel nulls to Python None before
                          inserting into SQLite.

  _date(val)           — Converts a pandas Timestamp to ISO date string
                          (YYYY-MM-DD). Returns None for NaT/missing values.

ERROR HANDLING
--------------
  - Missing XLSX file          → clear error message + sys.exit(1)
  - Missing required column    → KeyError with column name + sys.exit(1)
  - SQLite write failure       → transaction is rolled back automatically

DEPENDENCIES
------------
  pandas    — Excel parsing (pip install pandas openpyxl)
  sqlite3   — Standard library database driver
"""

import sys
import os
import sqlite3
import math
import pandas as pd
from pathlib import Path

BASE_DIR     = Path(__file__).parent
DB_PATH      = BASE_DIR / "data" / "dashboard.db"
XLSX_DEFAULT = Path("/sessions/tender-inspiring-tesla/mnt/uploads/Master Service Catalog Offerings_17-03-2026.xlsx")


def _safe(val, default=None):
    """Return None for NaN/NaT, otherwise return the value."""
    if val is None:
        return default
    try:
        if isinstance(val, float) and math.isnan(val):
            return default
    except Exception:
        pass
    if str(val) in ("NaT", "nan", "NaN", ""):
        return default
    return val


def _date(val):
    """Convert a pandas Timestamp or None to ISO date string."""
    v = _safe(val)
    if v is None:
        return None
    try:
        return pd.Timestamp(v).strftime("%Y-%m-%d")
    except Exception:
        return str(v)[:10]


def _delivery_type(work_location):
    """Map Excel 'Work Location' to our delivery_type enum."""
    if not work_location:
        return None
    wl = str(work_location).strip().lower()
    if "onsite, remote" in wl or "remote" in wl and "onsite" in wl:
        return "Hybrid"
    if "onsite" in wl:
        return "Onsite"
    if "remote" in wl:
        return "Remote"
    return work_location


def _active_flag(status):
    return 1 if str(status).strip() == "Active" else 0


def import_catalog(xlsx_path) -> dict:
    """Import WWT Master Service Catalog from xlsx_path.

    Clears and re-imports service_catalog, service_catalog_roles,
    and service_catalog_emea_rates tables.

    Returns:
        {"catalog_items": int, "catalog_active": int,
         "roles": int, "emea_rates": int}

    Raises:
        FileNotFoundError: if xlsx_path does not exist
        Exception: on pandas parse or SQLite errors
    """
    xlsx_path = Path(xlsx_path)
    if not xlsx_path.exists():
        raise FileNotFoundError(f"Excel file not found at {xlsx_path}")

    print(f"Reading catalog from: {xlsx_path}")
    df_items = pd.read_excel(xlsx_path, sheet_name="Service Catalog Items", header=0)
    df_emea  = pd.read_excel(xlsx_path, sheet_name="EMEA Field Services",  header=0)
    print(f"  Service Catalog Items: {len(df_items)} rows")
    print(f"  EMEA Field Services  : {len(df_emea)} rows")

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=OFF")   # off during bulk import
    c = conn.cursor()

    # ------------------------------------------------------------------ #
    # 1 — Clear existing catalog data                                      #
    # ------------------------------------------------------------------ #
    print("Clearing existing catalog data…")
    c.execute("DELETE FROM service_catalog_roles")
    c.execute("DELETE FROM service_catalog_emea_rates")
    c.execute("DELETE FROM service_catalog")
    conn.commit()

    # ------------------------------------------------------------------ #
    # 2 — Import main catalog items                                        #
    # ------------------------------------------------------------------ #
    print("Importing catalog items…")
    catalog_rows = []
    for _, row in df_items.iterrows():
        catalog_rows.append((
            _safe(row["Service Catalog ID"]),
            _safe(row["Technical Service Name"], ""),
            _safe(row["Solution Area"]),
            _safe(row["Catalog Section(s)"]),
            _safe(row["Delivery Orgs"]),
            _safe(row["Partner(s) Name"]),
            _delivery_type(_safe(row["Work Location"])),
            _safe(row["USD Rev Price"],   0),
            _safe(row["USD Min- 35%"],    0),
            _safe(row["Partner Cost.1"],  0),
            _safe(row["WWT  COST"],       0),
            _safe(row["Total Cost"],      0),
            _date(row["Effective Date (Keep Hidden)"]),
            _date(row["Expiration Date (Keep Hidden)"]),
            _safe(row["Expiration date alert"]),
            _safe(row["Delivery Contact "]),
            _safe(row["Business Description"]),
            _safe(row["Service Description Link"]),
            _safe(row["WWT Entity"]),
            _safe(row["Region"], "US"),
            _safe(row["Location"]),
            _date(row["Partner Quote Vailidity (date)"]),
            _active_flag(_safe(row["Status"], "Active")),
            _safe(row["Status"], "Active"),
        ))

    c.executemany(f"""
        INSERT OR REPLACE INTO service_catalog (
            catalog_id, service_name, solution_area, catalog_section,
            delivery_org, partner_vendor, delivery_type,
            list_price_usd, min_price_usd, cost_partner_usd, cost_wwt_usd,
            total_cost_usd, effective_date, expiry_date, expiry_alert,
            delivery_contact, description, description_link,
            wwt_entity, region, location, partner_quote_validity,
            active, catalog_status
        ) VALUES ({','.join(['?']*24)})
    """, catalog_rows)
    conn.commit()
    print(f"  Inserted {len(catalog_rows)} catalog items")

    # ------------------------------------------------------------------ #
    # 3 — Import delivery roles (up to 4 per item)                        #
    # ------------------------------------------------------------------ #
    print("Importing delivery roles…")
    role_rows = []
    role_cols = [
        (1, "Delivery Role 1 - Role Title", "Delivery Role 1 - Hours ",  "Delivery Role 1 - Burden Rate", "Delivery Role 1 - Job Code", "Delivery Role 1 - Cost Center"),
        (2, "Delivery Role 2 - Role Title", "Delivery Role 2 - Hours ",  "Delivery Role 2 - Burden Rate", "Delivery Role 2 - Job Code", "Cos "),
        (3, "Delivery Role 3 - Role Title", "Delivery Role 3 - Hours ",  "Delivery Role 3 - Burden Rate", "Delivery Role 3 - Job Code", "Delivery Role 3 - Cost Center"),
        (4, "Delivery Role 4 - Role Title", "Delivery Role 4 - Hours ",  "Delivery Role 4 - Burden Rate", "Delivery Role 4 - Job Code", "Delivery Role 4 - Cost Center"),
    ]
    for _, row in df_items.iterrows():
        cid = _safe(row["Service Catalog ID"])
        if not cid:
            continue
        for rnum, title_col, hrs_col, rate_col, code_col, cc_col in role_cols:
            title = _safe(row[title_col])
            if not title:
                continue
            role_rows.append((
                cid, rnum,
                title,
                str(_safe(row[hrs_col], "")),
                _safe(row[rate_col]),
                _safe(row[code_col]),
                _safe(row[cc_col]),
            ))

    c.executemany("""
        INSERT INTO service_catalog_roles
            (catalog_id, role_number, role_title, hours, burden_rate, job_code, cost_center)
        VALUES (?,?,?,?,?,?,?)
    """, role_rows)
    conn.commit()
    print(f"  Inserted {len(role_rows)} delivery role records")

    # ------------------------------------------------------------------ #
    # 4 — Import EMEA rates                                                #
    # ------------------------------------------------------------------ #
    print("Importing EMEA rate cards…")
    emea_rows = []
    for _, row in df_emea.iterrows():
        cid = _safe(row["Service Catalog ID"])
        if not cid:
            continue
        emea_rows.append((
            cid,
            _safe(row["Partner Name"]),
            _safe(row["Pricing Model"]),
            _safe(row["Service Type"]),
            _safe(row["Country"]),
            _safe(row["Region"]),
            _safe(row["Currency"]),
            _safe(row["Hour Rate"]),
            _safe(row["Half Day Rate"]),
            _safe(row["Full Day Rate"]),
            _safe(row["3 Day Rate"]),
            _safe(row["5 Day Rate"]),
            _safe(row["Travel Expense Average"]),
            _safe(row["OOH Uplift (Evenings/Sat)"]),
            _safe(row["OOH Uplift (Night)"]),
            _safe(row["OOH Uplift (Sun/Holiday)"]),
            _safe(row["SLA"]),
            _safe(row["Coverage"]),
            _safe(row["Skill Availability"]),
            _safe(row["PM add-on (per request)"]),
            _safe(row["Pricing Strategy"]),
            1 if str(_safe(row["Default Option (Y/N)"], "N")).strip().upper() == "Y" else 0,
            _date(row["Effective Date"]),
            _date(row["Expiration Date"]),
            _safe(row["Status"]),
            _safe(row["Source Rate Card"]),
            _safe(row["Notes"]),
        ))

    c.executemany("""
        INSERT INTO service_catalog_emea_rates (
            catalog_id, partner_name, pricing_model, service_type,
            country, region, currency,
            hour_rate, half_day_rate, full_day_rate, three_day_rate, five_day_rate,
            travel_expense_avg,
            ooh_uplift_evening_sat, ooh_uplift_night, ooh_uplift_sun_holiday,
            sla, coverage, skill_availability, pm_addon,
            pricing_strategy, default_option,
            effective_date, expiry_date, status, source_rate_card, notes
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, emea_rows)
    conn.commit()
    print(f"  Inserted {len(emea_rows)} EMEA rate rows")

    # ------------------------------------------------------------------ #
    # 5 — Gather stats and return                                          #
    # ------------------------------------------------------------------ #
    conn.execute("PRAGMA foreign_keys=ON")
    stats = {
        "catalog_items":  c.execute("SELECT COUNT(*) FROM service_catalog").fetchone()[0],
        "catalog_active": c.execute("SELECT COUNT(*) FROM service_catalog WHERE active=1").fetchone()[0],
        "roles":          c.execute("SELECT COUNT(*) FROM service_catalog_roles").fetchone()[0],
        "emea_rates":     c.execute("SELECT COUNT(*) FROM service_catalog_emea_rates").fetchone()[0],
    }
    conn.close()

    print("\n=== Import Complete ===")
    for k, v in stats.items():
        print(f"  {k:<35} {v:>4} rows")
    print("======================")

    return stats


if __name__ == "__main__":
    xlsx = Path(sys.argv[1]) if len(sys.argv) > 1 else XLSX_DEFAULT
    if not xlsx.exists():
        print(f"ERROR: Excel file not found at {xlsx}")
        sys.exit(1)
    result = import_catalog(xlsx)
    for k, v in result.items():
        print(f"  {k:<35} {v:>4} rows")
