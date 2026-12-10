"""Check whether the four-column pattern from Apple generalizes to Microsoft."""

import argparse
import hashlib
import json
import re
from importlib.metadata import version
from pathlib import Path

import requests
from bs4 import BeautifulSoup


SOURCE = "https://www.microsoft.com/investor/reports/ar24/index.html"
HERE = Path(__file__).resolve().parent


def extract(html):
    soup = BeautifulSoup(html, "html.parser")
    section = soup.select_one("article#income-statements")
    if section is None or section.h2.get_text(strip=True) != "INCOME STATEMENTS":
        raise ValueError("Income statement heading missing")
    tables = [table for table in section.find_all("table")
              if any(cell.get_text(" ", strip=True) == "Total revenue"
                     for cell in table.find_all(["td", "th"]))]
    if len(tables) != 1:
        raise ValueError("Expected one table containing a total revenue row")
    rows = [[cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
            for row in tables[0].find_all("tr")]
    if "(In millions, except per share amounts)" not in rows[0]:
        raise ValueError("Unexpected units")
    headings = next(row for row in rows if row[0] == "Year Ended June 30,")
    revenue = next(row for row in rows if row[0] == "Total revenue")
    if len(headings) != len(revenue):
        raise ValueError("Headers and row have different widths")
    amounts = {}
    for header, cell in zip(headings[1:], revenue[1:], strict=True):
        if not header and not cell:
            continue
        if not re.fullmatch(r"[0-9]{4}", header) or not re.fullmatch(r"[0-9,]+", cell):
            raise ValueError("Unexpected year or number")
        if header in amounts:
            raise ValueError(f"Repeated year: {header}")
        amounts[header] = int(cell.replace(",", ""))
    if not {"2024", "2023"} <= amounts.keys():
        raise ValueError("Missing target year")
    positions = list(amounts.values())[2:4]
    return {
        "source_url": SOURCE + "#income-statements", "source_sha256": hashlib.sha256(html).hexdigest(),
        "issuer": "Microsoft Corporation", "metric": "Total revenue", "unit": "USD millions",
        "period_heading": headings[0], "raw_header_cells": headings, "raw_revenue_cells": revenue,
        "number_of_numeric_columns": len(amounts), "annual_amounts_by_year": amounts,
        "apple_four_column_slice_applied_to_numeric_columns": positions,
        "fixed_slice_matches_two_target_years": positions == [amounts["2024"], amounts["2023"]],
        "tools": {pkg: version(pkg) for pkg in ("requests", "beautifulsoup4")},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html", type=Path, help="Use a saved copy of the official HTML offline")
    args = parser.parse_args()
    if args.html:
        html = args.html.read_bytes()
    else:
        res = requests.get(SOURCE, timeout=25)
        res.raise_for_status()
        html = res.content
    data = extract(html)
    (HERE / "result.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(data["number_of_numeric_columns"], data["annual_amounts_by_year"])
    print("Numeric columns [2:4]:", data["apple_four_column_slice_applied_to_numeric_columns"])


if __name__ == "__main__":
    main()
