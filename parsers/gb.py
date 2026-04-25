"""
parsers/gb.py — SMMT UK Parser
--------------------------------
Handles two data shapes:
  1. Raw text extracted from SMMT press-release PDFs
  2. SMMT monthly summary table (copy-pasted or scraped HTML)

SMMT publishes month-by-month press releases with a table like:

    Month       BEV     PHEV    HEV     MHEV    Total
    January     ...     ...     ...     ...     ...

Each press release covers one month. The PDF text is extracted by crawler.py
and stored as raw_data/GB_*.json.

We also include a fixture loader for hand-curated CSV fallback
(useful while live scraping is being developed).
"""

import csv
import io
import logging
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

# Allow running standalone for debugging
if __package__ is None:
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from processor import Registration
else:
    from processor import Registration

log = logging.getLogger("parser.gb")

# ── SMMT column aliases ───────────────────────────────────────────────────────
# SMMT uses various spellings across years; normalise them all.
_ENERGY_ALIASES = {
    "bev":      "BEV",
    "battery electric": "BEV",
    "pure electric":    "BEV",
    "phev":     "PHEV",
    "plug-in hybrid": "PHEV",
    "plug in hybrid": "PHEV",
    "hev":      "HEV",
    "hybrid":   "HEV",
    "full hybrid": "HEV",
    "mhev":     "MHEV",
    "mild hybrid": "MHEV",
    "ice":      "ICE",
    "petrol":   "ICE",
    "diesel":   "ICE",
    "total":    None,  # skip total rows
}

_MONTH_MAP = {
    "january": 1,  "jan": 1,
    "february": 2, "feb": 2,
    "march": 3,    "mar": 3,
    "april": 4,    "apr": 4,
    "may": 5,
    "june": 6,     "jun": 6,
    "july": 7,     "jul": 7,
    "august": 8,   "aug": 8,
    "september": 9,"sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11,"nov": 11,
    "december": 12,"dec": 12,
}

_VP_KEYWORDS  = ("car", "passenger", "pc", "private", "vp")
_VUL_KEYWORDS = ("van", "lcv", "light commercial", "vul")


# ── Helpers ───────────────────────────────────────────────────────────────────
def _parse_int(s: str) -> Optional[int]:
    """'12,345' → 12345; return None if unparseable."""
    s = s.strip().replace(",", "").replace(" ", "")
    if re.fullmatch(r"\d+", s):
        return int(s)
    return None


def _month_to_date(month_str: str, year: int) -> Optional[date]:
    m = _MONTH_MAP.get(month_str.strip().lower())
    if m:
        return date(year, m, 1)
    # Try numeric "2024-05" or "05/2024"
    m2 = re.match(r"(\d{4})[/-](\d{2})", month_str)
    if m2:
        return date(int(m2.group(1)), int(m2.group(2)), 1)
    m3 = re.match(r"(\d{2})[/-](\d{4})", month_str)
    if m3:
        return date(int(m3.group(2)), int(m3.group(1)), 1)
    return None


def _normalise_energy(raw: str) -> Optional[str]:
    key = raw.strip().lower()
    for alias, norm in _ENERGY_ALIASES.items():
        if alias in key:
            return norm  # None means "skip"
    return "unknown"


def _guess_vehicle_type(context: str) -> str:
    lc = context.lower()
    if any(k in lc for k in _VUL_KEYWORDS):
        return "VUL"
    return "VP"  # default for SMMT (most data is passenger cars)


# ── Main parser ───────────────────────────────────────────────────────────────
def parse(raw: dict) -> list[Registration]:
    """
    Entry point called by processor.py.
    raw = {country_iso, org_name, source_url, crawled_at, pages: [{page, text}]}
    """
    source_url = raw.get("source_url", "")
    records: list[Registration] = []

    for page_obj in raw.get("pages", []):
        text = page_obj.get("text", "")
        records.extend(_parse_page(text, source_url))

    log.info("[GB] parsed %d records from %d pages", len(records), len(raw.get("pages", [])))
    return records


def _parse_page(text: str, source_url: str) -> list[Registration]:
    """
    Try multiple extraction strategies on a single page of text.
    Strategy 1: SMMT standard monthly table pattern
    Strategy 2: Year-total summary table
    """
    records = []

    # Detect year in the page
    year_match = re.search(r"\b(20\d{2})\b", text)
    year = int(year_match.group(1)) if year_match else datetime_year_fallback()

    # ── Strategy 1 : tabular lines ────────────────────────────────────────────
    # Look for lines like:  "January    1,234   567   890   ..."
    # after a header line mentioning BEV / PHEV
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    header_idx = _find_header_line(lines)
    if header_idx is not None:
        col_types = _parse_header(lines[header_idx])
        vehicle_type = _guess_vehicle_type("\n".join(lines[max(0, header_idx - 5):header_idx]))
        for line in lines[header_idx + 1:]:
            rec = _parse_data_line(line, col_types, year, vehicle_type, source_url)
            if rec:
                records.extend(rec)
        if records:
            return records

    # ── Strategy 2 : inline mentions  ────────────────────────────────────────
    # e.g. "3,456 battery electric vehicles were registered in March 2024"
    records.extend(_parse_inline_mentions(text, source_url))
    return records


def _find_header_line(lines: list[str]) -> Optional[int]:
    """Find the index of the table header row."""
    for i, line in enumerate(lines):
        lc = line.lower()
        if ("bev" in lc or "battery" in lc or "electric" in lc) and (
            "phev" in lc or "hybrid" in lc or "total" in lc
        ):
            return i
    return None


def _parse_header(header: str) -> list[Optional[str]]:
    """Return a list of normalised energy types per column (None = skip)."""
    tokens = re.split(r"\s{2,}|\t", header)
    return [_normalise_energy(t) if t.strip() else None for t in tokens]


def _parse_data_line(
    line: str,
    col_types: list[Optional[str]],
    year: int,
    vehicle_type: str,
    source_url: str,
) -> list[Registration]:
    tokens = re.split(r"\s{2,}|\t", line)
    if not tokens:
        return []

    # First token should be the month name
    dt = _month_to_date(tokens[0], year)
    if dt is None:
        return []

    recs = []
    for col_idx, energy in enumerate(col_types[1:], start=1):
        if energy is None:
            continue
        if col_idx >= len(tokens):
            break
        val = _parse_int(tokens[col_idx])
        if val is None:
            continue
        recs.append(
            Registration(
                country="GB",
                date=dt,
                vehicle_type=vehicle_type,
                energy_type=energy,
                units=val,
                is_estimated=False,
                source_url=source_url,
            )
        )
    return recs


def _parse_inline_mentions(text: str, source_url: str) -> list[Registration]:
    """
    Catch patterns like:
      "12,345 battery electric vehicles … in March 2024"
    """
    recs = []
    pattern = re.compile(
        r"([\d,]+)\s+(battery electric|bev|plug.in hybrid|phev|hybrid|hev)\s+"
        r"(?:vehicles?|cars?|vans?).*?"
        r"(?:in\s+)?(january|february|march|april|may|june|july|august|"
        r"september|october|november|december)\s+(20\d{2})",
        re.IGNORECASE,
    )
    for m in pattern.finditer(text):
        val = _parse_int(m.group(1))
        energy = _normalise_energy(m.group(2))
        month_str = m.group(3)
        year = int(m.group(4))
        dt = _month_to_date(month_str, year)
        if val and energy and dt:
            recs.append(
                Registration(
                    country="GB",
                    date=dt,
                    vehicle_type="VP",
                    energy_type=energy,
                    units=val,
                    is_estimated=False,
                    source_url=source_url,
                )
            )
    return recs


def datetime_year_fallback() -> int:
    from datetime import datetime
    return datetime.utcnow().year


# ── CSV fixture loader (hand-curated data) ────────────────────────────────────
def parse_csv_fixture(csv_text: str, source_url: str = "fixture") -> list[Registration]:
    """
    Parse a hand-curated CSV with columns:
      date,vehicle_type,energy_type,units,is_estimated
    Useful for bootstrapping the DB before live scraping is ready.
    """
    recs = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        try:
            dt = date.fromisoformat(row["date"])
            recs.append(
                Registration(
                    country="GB",
                    date=dt,
                    vehicle_type=row["vehicle_type"].upper(),
                    energy_type=row["energy_type"].upper(),
                    units=int(row["units"]),
                    is_estimated=row.get("is_estimated", "0") in ("1", "true", "True"),
                    source_url=source_url,
                )
            )
        except (KeyError, ValueError) as e:
            log.warning("Skipping malformed CSV row %s: %s", row, e)
    return recs


# ── Standalone test ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    """Quick smoke-test with synthetic data."""
    import json

    sample_text = """
    SMMT New Car Registrations – March 2024

    Registrations by fuel type – Passenger Cars

                BEV     PHEV    HEV     MHEV    Petrol  Diesel  Total
    January     5,123   2,341   3,210   1,890   18,432  4,521   35,517
    February    4,890   2,112   3,052   1,743   17,211  4,102   33,110
    March       6,782   2,987   4,201   2,341   21,432  5,021   42,764
    """

    raw = {
        "country_iso": "GB",
        "org_name": "SMMT",
        "source_url": "https://www.smmt.co.uk/test",
        "crawled_at": "2024-04-01T00:00:00",
        "pages": [{"page": 1, "text": sample_text}],
    }

    records = parse(raw)
    print(f"Parsed {len(records)} records:")
    for r in records:
        print(f"  {r}")