"""Extract revenue cells from Amazon's fourth-quarter 2024 earnings release."""

import argparse
import hashlib
import json
import re
from pathlib import Path

import requests
from bs4 import BeautifulSoup


SOURCE = "https://ir.aboutamazon.com/news-release/news-release-details/2025/Amazon-com-Announces-Fourth-Quarter-Results/default.aspx"
TABLE = "Consolidated Statements of Operations"
PERIODS = {"Three Months Ended December 31,": "Q4", "Twelve Months Ended December 31,": "FY"}
HERE = Path(__file__).parent


def expanded_row(tr):
    values = []
    for td in tr.find_all(["td", "th"], recursive=False):
        if td.get("rowspan", "1") != "1":
            raise ValueError("Unexpected vertical span in the income statement")
        values.extend([td.get_text(" ", strip=True)] * int(td.get("colspan", 1)))
    return values


def extract(source):
    soup = BeautifulSoup(source, "html.parser")
    tables = [t for t in soup.find_all("table") if TABLE in t.find("tr").get_text(" ", strip=True)]
    if len(tables) != 1:
        raise ValueError("Cannot uniquely locate the Consolidated Statements of Operations")
    rows = [expanded_row(tr) for tr in tables[0].find_all("tr")]
    if "AMAZON.COM, INC." not in rows[0][0] or "(in millions, except per share data)" not in rows[0][0]:
        raise ValueError("Issuer or display units changed")
    months, = [r for r in rows if set(PERIODS) <= set(r)]
    years, = [r for r in rows if any(re.fullmatch(r"[0-9]{4}", value) for value in r)
              and all(not value or re.fullmatch(r"[0-9]{4}", value) for value in r)]
    (row_index, amounts), = [(i, r) for i, r in enumerate(rows) if r[0] == "Total net sales"]
    cells = []
    for col_index, (period_label, year, value) in enumerate(zip(months, years, amounts, strict=True)):
        if not year and value in {"", "Total net sales", "$"}:
            continue
        if period_label not in PERIODS or not re.fullmatch(r"[0-9]{4}", year) or not re.fullmatch(r"[0-9]{1,3}(,[0-9]{3})*", value):
            raise ValueError(f"Unexpected data at row {row_index}, column {col_index}")
        cells.append({
            "id": f"ops-r{row_index}-c{col_index}", "issuer": "AMZN", "metric": "revenue",
            "fiscal_year": int(year), "period": PERIODS[period_label], "amount": value.replace(",", ""),
            "unit": "USD million", "row_label": amounts[0], "column_label": f"{period_label} {year}",
        })
    if {(c["period"], c["fiscal_year"]) for c in cells} != {(p, y) for p in ("Q4", "FY") for y in (2023, 2024)} or len(cells) != 4:
        raise ValueError("Expected four distinct year/period combinations")
    # The surrounding website may change independently of the statement.
    normalized = json.dumps(cells, sort_keys=True, separators=(",", ":")).encode()
    return {
        "source_url": SOURCE, "source_locator": TABLE, "source_sha256": hashlib.sha256(source).hexdigest(),
        "cells_sha256": hashlib.sha256(normalized).hexdigest(), "cells": cells,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html", type=Path, help="Read a saved release instead of fetching it")
    args = parser.parse_args()
    if args.html:
        source = args.html.read_bytes()
    else:
        response = requests.get(SOURCE, timeout=30)
        response.raise_for_status()
        source = response.content
    evidence = extract(source)
    (HERE / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    excerpt = [
        "AMAZON.COM, INC. | Consolidated Statements of Operations (unaudited)",
        SOURCE, "USD in millions, except per share data", "",
        "Row | Column header | Displayed value | Cell ID",
    ]
    for c in evidence["cells"]:
        excerpt.append(f"{c['row_label']} | {c['column_label']} | {int(c['amount']):,} | {c['id']}")
    (HERE / "excerpt.txt").write_text("\n".join(excerpt) + "\n", encoding="utf-8")
    print("\n".join(excerpt))


if __name__ == "__main__":
    main()
