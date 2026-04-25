"""
parsers/fr.py — PFA France Parser
----------------------------------
Extrait les données du dossier de presse mensuel de la PFA (PDF).
Le tableau principal des énergies se trouve généralement vers la page 15.
"""

import logging
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

# Compatibilité pour l'exécution standalone (tests)
if __package__ is None:
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from processor import Registration
else:
    from processor import Registration

log = logging.getLogger("parser.fr")

_MONTH_MAP = {
    "janvier": 1, "février": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12
}

def parse(raw: dict) -> list[Registration]:
    """Point d'entrée du parser appelé par processor.py"""
    source_url = raw.get("source_url", "")
    records = []
    pages = raw.get("pages",[])

    # 1. Trouver la date du document (souvent sur la page 1)
    report_date = _find_date(pages)
    if not report_date:
        log.warning("[FR] Impossible de trouver la date du rapport (ex: 'décembre 2025').")
        return records

    # 2. Chercher la page contenant le tableau "par type d'énergie"
    for page_obj in pages:
        text = page_obj.get("text", "")
        if "par type d'énergie" in text.lower() and "essence" in text.lower():
            records.extend(_parse_energy_page(text, report_date, source_url))
            break  # On a trouvé la bonne page, on arrête

    log.info("[FR] %d enregistrements (énergies consolidées) générés.", len(records))
    return records


def _find_date(pages: list[dict]) -> Optional[date]:
    """Cherche une mention de type 'décembre 2025' pour dater l'extraction."""
    pattern = re.compile(
        r"(janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre)\s+(20\d{2})",
        re.IGNORECASE
    )
    for page in pages:
        m = pattern.search(page.get("text", ""))
        if m:
            month_str = m.group(1).lower()
            year = int(m.group(2))
            return date(year, _MONTH_MAP[month_str], 1)
    return None


def _parse_energy_page(text: str, report_date: date, source_url: str) -> list[Registration]:
    """Parse la page listant les unités par énergie."""
    records = []
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    labels = []
    data_rows =[]

    # Regex pour capter les libellés de la colonne de gauche
    label_pattern = re.compile(
        r"^(Essence|Diesel|Hybride.*|dont hybride.*|Electrique.*|dont hydrogène|Autres|Superethanol|GNV|GPL)$",
        re.IGNORECASE
    )
    # Regex pour capter les lignes de chiffres : YTD N-1 (unités, %), YTD N (unités, %)
    # Ex: "507 756 29,5 345 233 21,2"
    data_pattern = re.compile(r"^([\d\s]+)\s+(\d+,\d)\s+([\d\s]+)\s+(\d+,\d)$")

    for line in lines:
        if label_pattern.match(line):
            labels.append(line)
        elif data_pattern.match(line):
            data_rows.append(line)

    energy_totals = {}

    # Associer chaque libellé à sa ligne de valeurs correspondante
    for lbl, row in zip(labels, data_rows):
        lbl_lower = lbl.lower()
        energy_type = None
        
        # Mapping métier : consolider Essence et Diesel en ICE, etc.
        if "essence" in lbl_lower or "diesel" in lbl_lower:
            energy_type = "ICE"
        elif "dont hybride rechargeable" in lbl_lower:
            energy_type = "PHEV"
        elif "dont hybride" in lbl_lower and "rechargeable" not in lbl_lower:
            energy_type = "HEV"
        elif "electrique" in lbl_lower or "électrique" in lbl_lower:
            energy_type = "BEV"
        else:
            continue  # On ignore "Hybride*" (qui est le total HEV+PHEV), GNV, etc.

        m = data_pattern.match(row)
        if m and energy_type:
            # Le groupe 3 correspond au volume "YTD de l'année en cours"
            units_str = re.sub(r"\s+", "", m.group(3)) 
            try:
                # Accumuler dans le dict (ex: Essence + Diesel -> ICE)
                energy_totals[energy_type] = energy_totals.get(energy_type, 0) + int(units_str)
            except ValueError:
                pass

    # Générer les objets Registration consolidés
    for etype, total_units in energy_totals.items():
        records.append(
            Registration(
                country="FR",
                date=report_date,
                vehicle_type="VP",
                energy_type=etype,
                units=total_units,
                is_estimated=False,
                source_url=source_url,
            )
        )

    return records


# ── Standalone test ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    """Smoke-test reproduisant l'OCR exact du PDF PFA"""
    sample_text = """
    Essence
    Diesel
    Hybride*
     dont hybride
     dont hybride rechargeable**
    Electrique
     dont hydrogène
    Autres
    Superethanol
    GNV
    GPL
    507 756 29,5 345 233 21,2
    124 952 7,3 79 397 4,9
    735 288 42,8 823 625 50,5
    588 890 34,3 714 998 43,8
    146 398 8,5 108 627 6,7
    291 143 16,9 327 234 20,0
    529 0,0 311 0,0
    1 0,0 1 157 0,1
    1 534 0,1 1 0,0
    81 0,0 8 0,0
    57 661 3,4 55 499 3,4
    """

    raw = {
        "country_iso": "FR",
        "source_url": "https://pfa-auto.fr/wp-content/uploads/2026/01/Dossier-de-presse-PFA.pdf",
        "pages":[
            {"page": 1, "text": "Le marché automobile français\ndécembre 2025\n"},
            {"page": 15, "text": "Marché français (VP) par type d'énergie\nJanvier à décembre 2025\n" + sample_text}
        ]
    }

    records = parse(raw)
    print(f"Extraction réussie : {len(records)} catégories générées")
    for r in records:
        print(f"  - {r.energy_type:4} : {r.units} unités")