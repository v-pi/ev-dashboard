"""
crawler.py — EV Dashboard Data Pipeline
----------------------------------------
Downloads and extracts text from PDF/HTML sources.
Each source is registered in SOURCES_REGISTRY.
Run: python crawler.py [--country GB] [--force]
"""

import argparse
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
import pypdfium2 as pdfium

# ── Logging ──────────────────────────────────────────────────────────────────
LOG_DIR = Path("logs")
LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_DIR / "crawler.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("crawler")

# ── Raw data storage ──────────────────────────────────────────────────────────
RAW_DIR = Path("raw_data")
RAW_DIR.mkdir(exist_ok=True)


# ── Source registry ───────────────────────────────────────────────────────────
@dataclass
class Source:
    country_iso: str          # ISO 3166-1 alpha-2 (GB, US, NO, …)
    org_name: str             # SMMT, OFV, JAMA, …
    label: str                # human-readable description
    url: str                  # direct PDF or landing page URL
    is_pdf: bool = True       # False → will need Playwright (HTML table)
    # Optional: if the URL points to a listing page, the regex that matches
    # the actual PDF links on that page
    pdf_link_pattern: Optional[str] = None
    notes: str = ""
    # Populated at runtime
    local_path: Optional[Path] = field(default=None, repr=False)


# ── Register every source here ────────────────────────────────────────────────
SOURCES_REGISTRY: list[Source] = [
    # ── France ────────────────────────────────────────────────────────────────
    Source(
        country_iso="FR",
        org_name="PFA",
        label="PFA Dossier de Presse",
        # Page parente où la PFA publie généralement ses rapports mensuels
        url="https://pfa-auto.fr/marche-automobile/", 
        is_pdf=True,
        # Ce regex va chercher n'importe quel lien vers le dossier de presse du mois
        pdf_link_pattern=r"wp-content/uploads/.*Dossier-de-presse-PFA.*\.pdf",
        notes="Données YTD par énergie extraites du tableau principal",
    ),
    # ── UK ────────────────────────────────────────────────────────────────────
    Source(
        country_iso="GB",
        org_name="SMMT",
        label="SMMT Monthly EV Registrations Report",
        url="https://www.smmt.co.uk/vehicle-data/evs-and-afvs-registered/",
        is_pdf=False,       # SMMT publishes Excel + press releases; we scrape the press page
        notes="BEV/PHEV/HEV monthly breakdown, clean data",
    ),
    # ── Norway ────────────────────────────────────────────────────────────────
    Source(
        country_iso="NO",
        org_name="OFV",
        label="OFV Monthly New Registrations",
        url="https://ofv.no/bilsalget/bilsalget-i-tall",
        is_pdf=False,
        notes="Very granular; almost per-chassis data",
    ),
    # ── Japan ─────────────────────────────────────────────────────────────────
    Source(
        country_iso="JP",
        org_name="JAMA",
        label="JAMA Monthly Production & Sales",
        url="https://www.jama.or.jp/statistics/facts/four_wheeled/",
        is_pdf=False,
        notes="Heavy on HEV; NEV breakdown requires extra parsing",
    ),
    # ── Brazil ────────────────────────────────────────────────────────────────
    Source(
        country_iso="BR",
        org_name="ANFAVEA",
        label="ANFAVEA Monthly Report",
        url="https://anfavea.com.br/site/en/publicacoes-em-ingles/",
        is_pdf=True,
        pdf_link_pattern=r"Anfavea-Carta.*\.pdf",
        notes="Monthly PDF with production + licensing stats",
    ),
    # ── USA ───────────────────────────────────────────────────────────────────
    Source(
        country_iso="US",
        org_name="Argonne",
        label="Argonne National Lab — Light Duty EV Sales",
        url="https://afdc.energy.gov/data/10567",
        is_pdf=False,
        notes="Best synthesis for US nationwide NEV sales",
    ),
    # ── China ─────────────────────────────────────────────────────────────────
    Source(
        country_iso="CN",
        org_name="CPCA",
        label="CPCA Passenger Car Sales (NEV)",
        url="http://www.cpcaauto.com/newslist.php?types=csjd",
        is_pdf=False,
        notes="NEV = BEV + PHEV + FCEV; published mid-month for previous month",
    ),
]


# ── HTTP helpers ──────────────────────────────────────────────────────────────
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _slug(source: Source) -> str:
    """Stable filename slug for a source."""
    digest = hashlib.md5(source.url.encode()).hexdigest()[:8]
    return f"{source.country_iso}_{source.org_name}_{digest}"


def download_pdf(url: str, dest: Path, force: bool = False) -> Path:
    """Download a PDF to *dest*, skip if already present unless *force*."""
    if dest.exists() and not force:
        log.info("  ↳ cached: %s", dest.name)
        return dest

    log.info("  ↳ downloading: %s", url)
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=60) as client:
        r = client.get(url)
        r.raise_for_status()

    dest.write_bytes(r.content)
    log.info("  ↳ saved %d KB → %s", len(r.content) // 1024, dest)
    time.sleep(1.5)  # polite delay
    return dest


def extract_pdf_text(pdf_path: Path) -> list[dict]:
    """
    Extract text page-by-page from a PDF using pypdfium2.
    Returns a list of dicts: [{page: int, text: str}, …]
    """
    doc = pdfium.PdfDocument(str(pdf_path))
    pages = []
    for i, page in enumerate(doc):
        text_page = page.get_textpage()
        text = text_page.get_text_range()
        text_page.close()
        page.close()
        pages.append({"page": i + 1, "text": text.strip()})
    doc.close()
    log.info("  ↳ extracted %d pages from %s", len(pages), pdf_path.name)
    return pages


def save_raw_extraction(source: Source, pages: list[dict]) -> Path:
    """Persist the raw extracted text as JSON for reproducibility/auditing."""
    out = RAW_DIR / f"{_slug(source)}.json"
    payload = {
        "country_iso": source.country_iso,
        "org_name": source.org_name,
        "source_url": source.url,
        "crawled_at": datetime.utcnow().isoformat(),
        "pages": pages,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("  ↳ raw extraction saved → %s", out)
    return out


# ── HTML / dynamic sources (Playwright stub) ──────────────────────────────────
def crawl_html_source(source: Source) -> list[dict]:
    """
    Placeholder for Playwright-based crawlers.
    Each country will have its own parser under parsers/.
    """
    log.warning(
        "[%s] HTML crawling not yet implemented for %s. "
        "Run the country-specific parser instead.",
        source.country_iso,
        source.org_name,
    )
    return []


# ── PDF link discovery ────────────────────────────────────────────────────────
def find_pdf_links(index_url: str, pattern: str) -> list[str]:
    """
    GET an index page and return hrefs matching *pattern*.
    Uses a simple regex; extend with BeautifulSoup if needed.
    """
    import re
    from urllib.parse import urljoin

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as client:
        r = client.get(index_url)
        r.raise_for_status()

    hrefs = re.findall(r'href=["\']([^"\']+)["\']', r.text)
    matched = [
        urljoin(index_url, h) for h in hrefs if re.search(pattern, h, re.IGNORECASE)
    ]
    log.info("  ↳ found %d PDF links on %s", len(matched), index_url)
    return matched


# ── Main pipeline ─────────────────────────────────────────────────────────────
def crawl_source(source: Source, force: bool = False) -> list[dict]:
    """
    Full pipeline for one source:
    1. Download / discover PDF links (or delegate to Playwright for HTML)
    2. Extract text with pypdfium2
    3. Persist raw JSON
    Returns the list of page-dicts (or [] for HTML stubs).
    """
    log.info("[%s] %s — %s", source.country_iso, source.org_name, source.label)

    if not source.is_pdf:
        return crawl_html_source(source)

    # Resolve actual PDF URL(s)
    if source.pdf_link_pattern:
        urls = find_pdf_links(source.url, source.pdf_link_pattern)
        if not urls:
            log.error("  ↳ no PDFs found matching pattern %s", source.pdf_link_pattern)
            return []
        pdf_url = urls[0]  # take the most recent (top of page)
    else:
        pdf_url = source.url

    # Derive local path
    fname = Path(urlparse(pdf_url).path).name or f"{_slug(source)}.pdf"
    local_pdf = RAW_DIR / f"{source.country_iso}_{fname}"
    source.local_path = local_pdf

    try:
        download_pdf(pdf_url, local_pdf, force=force)
        pages = extract_pdf_text(local_pdf)
        save_raw_extraction(source, pages)
        return pages
    except Exception as exc:
        log.error("  ↳ FAILED: %s", exc, exc_info=True)
        return []


def run(country_filter: Optional[str] = None, force: bool = False):
    sources = SOURCES_REGISTRY
    if country_filter:
        sources = [s for s in sources if s.country_iso == country_filter.upper()]
        if not sources:
            log.error("No source found for country '%s'", country_filter)
            return

    log.info("=== Crawler starting — %d source(s) ===", len(sources))
    results = {}
    for source in sources:
        pages = crawl_source(source, force=force)
        results[f"{source.country_iso}_{source.org_name}"] = {
            "pages_extracted": len(pages),
            "source_url": source.url,
        }

    # Summary
    log.info("=== Crawler done ===")
    for key, val in results.items():
        status = "✓" if val["pages_extracted"] else "✗ (stub/error)"
        log.info("  %s %s — %d pages", status, key, val["pages_extracted"])

    return results


# ── CLI ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EV Dashboard Crawler")
    parser.add_argument(
        "--country", "-c",
        help="ISO country code to crawl (e.g. GB, NO). Omit for all.",
        default=None,
    )
    parser.add_argument(
        "--force", "-f",
        action="store_true",
        help="Re-download even if local cache exists.",
    )
    args = parser.parse_args()
    run(country_filter=args.country, force=args.force)