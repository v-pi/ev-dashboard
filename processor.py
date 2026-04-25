"""
processor.py — EV Dashboard Data Normalizer
--------------------------------------------
Reads raw JSON extractions from raw_data/ (produced by crawler.py),
runs country-specific parsers, and upserts into electrification.db.

Schema
------
  registrations(country, date, vehicle_type, energy_type, units, is_estimated,
                source_url, source_archive_url, created_at)
  sources(id, country_iso, org_name, url, archive_url, fetched_at)

View
----
  v_monthly_stats  — BEV market share (%) per country per month

Run: python processor.py [--country GB] [--dry-run]
"""

import argparse
import importlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, date
from pathlib import Path
from typing import Optional

# ── Logging ───────────────────────────────────────────────────────────────────
log = logging.getLogger("processor")

# ── Paths ─────────────────────────────────────────────────────────────────────
RAW_DIR  = Path("raw_data")
DB_PATH  = Path("electrification.db")


# ── Domain model ─────────────────────────────────────────────────────────────
@dataclass
class Registration:
    """One normalised data point."""
    country: str          # ISO 3166-1 alpha-2
    date: date            # first day of the month
    vehicle_type: str     # VP (voiture particulière) | VUL (utilitaire léger)
    energy_type: str      # BEV | PHEV | HEV | ICE | NEV | MHEV
    units: int
    is_estimated: bool = False
    source_url: str = ""
    source_archive_url: str = ""  # Wayback Machine URL populated later


# ── Database bootstrap ────────────────────────────────────────────────────────
DDL_REGISTRATIONS = """
CREATE TABLE IF NOT EXISTS registrations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    country             TEXT    NOT NULL,          -- ISO 3166-1 alpha-2
    date                TEXT    NOT NULL,          -- YYYY-MM-DD (always day=1)
    vehicle_type        TEXT    NOT NULL           -- VP | VUL
                        CHECK(vehicle_type IN ('VP','VUL','unknown')),
    energy_type         TEXT    NOT NULL           -- BEV | PHEV | HEV | ICE | NEV | MHEV
                        CHECK(energy_type IN ('BEV','PHEV','HEV','ICE','NEV','MHEV','unknown')),
    units               INTEGER NOT NULL CHECK(units >= 0),
    is_estimated        INTEGER NOT NULL DEFAULT 0,  -- 0/1 (SQLite bool)
    source_url          TEXT    DEFAULT '',
    source_archive_url  TEXT    DEFAULT '',
    created_at          TEXT    DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now')),
    UNIQUE(country, date, vehicle_type, energy_type)  -- upsert target
);
"""

DDL_SOURCES = """
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    country_iso TEXT    NOT NULL,
    org_name    TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    archive_url TEXT    DEFAULT '',
    fetched_at  TEXT    NOT NULL,
    UNIQUE(country_iso, org_name, url)
);
"""

DDL_VIEW = """
CREATE VIEW IF NOT EXISTS v_monthly_stats AS
WITH monthly AS (
    SELECT
        country,
        date,
        vehicle_type,
        energy_type,
        SUM(units) AS units
    FROM registrations
    GROUP BY country, date, vehicle_type, energy_type
),
totals AS (
    SELECT country, date, vehicle_type, SUM(units) AS total_units
    FROM monthly
    GROUP BY country, date, vehicle_type
),
bev_phev AS (
    SELECT country, date, vehicle_type,
           SUM(CASE WHEN energy_type IN ('BEV','PHEV','NEV') THEN units ELSE 0 END) AS ev_units,
           SUM(CASE WHEN energy_type = 'BEV'                 THEN units ELSE 0 END) AS bev_units
    FROM monthly
    GROUP BY country, date, vehicle_type
)
SELECT
    t.country,
    t.date,
    t.vehicle_type,
    t.total_units,
    b.ev_units,
    b.bev_units,
    ROUND(100.0 * b.ev_units  / NULLIF(t.total_units, 0), 2) AS ev_share_pct,
    ROUND(100.0 * b.bev_units / NULLIF(t.total_units, 0), 2) AS bev_share_pct
FROM totals t
JOIN bev_phev b USING (country, date, vehicle_type)
ORDER BY t.country, t.date, t.vehicle_type;
"""


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(DDL_REGISTRATIONS + DDL_SOURCES)
    # Views must be created outside executescript for error visibility
    try:
        con.execute(DDL_VIEW)
        con.commit()
    except sqlite3.OperationalError as e:
        if "already exists" not in str(e):
            raise
    log.info("Database ready → %s", db_path)
    return con


# ── Upsert helpers ────────────────────────────────────────────────────────────
_UPSERT_REGISTRATION = """
INSERT INTO registrations
    (country, date, vehicle_type, energy_type, units, is_estimated,
     source_url, source_archive_url)
VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(country, date, vehicle_type, energy_type) DO UPDATE SET
    units              = excluded.units,
    is_estimated       = excluded.is_estimated,
    source_url         = excluded.source_url,
    source_archive_url = excluded.source_archive_url,
    created_at         = strftime('%Y-%m-%dT%H:%M:%S','now')
"""

_UPSERT_SOURCE = """
INSERT INTO sources (country_iso, org_name, url, fetched_at)
VALUES (?, ?, ?, ?)
ON CONFLICT(country_iso, org_name, url) DO UPDATE SET
    fetched_at = excluded.fetched_at
"""


def upsert_registrations(
    con: sqlite3.Connection,
    records: list[Registration],
    dry_run: bool = False,
) -> int:
    rows = [
        (
            r.country,
            r.date.isoformat(),
            r.vehicle_type,
            r.energy_type,
            r.units,
            int(r.is_estimated),
            r.source_url,
            r.source_archive_url,
        )
        for r in records
    ]
    if dry_run:
        log.info("  [DRY-RUN] Would upsert %d rows", len(rows))
        for row in rows[:5]:
            log.info("    %s", row)
        return len(rows)

    con.executemany(_UPSERT_REGISTRATION, rows)
    con.commit()
    log.info("  ↳ upserted %d rows", len(rows))
    return len(rows)


def upsert_source(
    con: sqlite3.Connection,
    country_iso: str,
    org_name: str,
    url: str,
) -> None:
    con.execute(
        _UPSERT_SOURCE,
        (country_iso, org_name, url, datetime.utcnow().isoformat()),
    )
    con.commit()


# ── Parser loader ─────────────────────────────────────────────────────────────
def load_parser(country_iso: str):
    """
    Dynamically load parsers/<country_iso_lower>.py
    Each module must expose:
        parse(raw_json_path: Path) -> list[Registration]
    """
    module_name = f"parsers.{country_iso.lower()}"
    try:
        mod = importlib.import_module(module_name)
        return mod
    except ModuleNotFoundError:
        log.warning("No parser found for %s (expected %s.py)", country_iso, module_name)
        return None


# ── Main pipeline ─────────────────────────────────────────────────────────────
def process_country(
    country_iso: str,
    con: sqlite3.Connection,
    dry_run: bool = False,
) -> int:
    """Find raw JSON files for *country_iso*, parse, and upsert."""
    parser_mod = load_parser(country_iso)
    if parser_mod is None:
        return 0

    raw_files = list(RAW_DIR.glob(f"{country_iso}_*.json"))
    if not raw_files:
        log.warning("[%s] No raw data files found in %s/", country_iso, RAW_DIR)
        return 0

    total = 0
    for raw_path in raw_files:
        log.info("[%s] Processing %s", country_iso, raw_path.name)
        try:
            with open(raw_path, encoding="utf-8") as fh:
                raw = json.load(fh)

            records: list[Registration] = parser_mod.parse(raw)
            log.info("  ↳ parser produced %d records", len(records))

            upsert_registrations(con, records, dry_run=dry_run)
            if not dry_run:
                upsert_source(
                    con,
                    country_iso=raw.get("country_iso", country_iso),
                    org_name=raw.get("org_name", "unknown"),
                    url=raw.get("source_url", ""),
                )
            total += len(records)
        except Exception as exc:
            log.error("  ↳ FAILED: %s", exc, exc_info=True)

    return total


def run(
    country_filter: Optional[str] = None,
    dry_run: bool = False,
    db_path: Path = DB_PATH,
):
    con = init_db(db_path)

    if country_filter:
        countries = [country_filter.upper()]
    else:
        # Auto-discover from raw_data/ filenames (e.g. GB_*.json → GB)
        countries = sorted(
            {p.name.split("_")[0] for p in RAW_DIR.glob("*.json")}
        )

    if not countries:
        log.warning("No raw data found. Run crawler.py first.")
        return

    log.info("=== Processor starting — countries: %s ===", ", ".join(countries))
    for iso in countries:
        n = process_country(iso, con, dry_run=dry_run)
        log.info("[%s] total records processed: %d", iso, n)

    # Print summary from DB
    if not dry_run:
        _print_summary(con)

    con.close()
    log.info("=== Processor done ===")


def _print_summary(con: sqlite3.Connection):
    rows = con.execute(
        "SELECT country, COUNT(*) as rows, SUM(units) as total_units "
        "FROM registrations GROUP BY country ORDER BY country"
    ).fetchall()
    log.info("── DB Summary ──────────────────────────────")
    for r in rows:
        log.info("  %s — %d month-rows, %d total units", r["country"], r["rows"], r["total_units"] or 0)
    log.info("────────────────────────────────────────────")


# ── CLI ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    )
    parser = argparse.ArgumentParser(description="EV Dashboard Processor")
    parser.add_argument("--country", "-c", help="ISO code (e.g. GB). Omit for all.")
    parser.add_argument("--dry-run", action="store_true", help="Parse but don't write to DB.")
    parser.add_argument("--db", default=str(DB_PATH), help="Path to SQLite DB.")
    args = parser.parse_args()
    run(
        country_filter=args.country,
        dry_run=args.dry_run,
        db_path=Path(args.db),
    )