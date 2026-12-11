"""Inspect two Microsoft annual reports for the same fiscal year's revenue."""

import argparse
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

from bs4 import BeautifulSoup


HERE = Path(__file__).resolve().parent


def cells(table):
    return [
        [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"], recursive=False)]
        for row in table.find_all("tr")
    ]


def exactly_one(items, label):
    values = list(items)
    if len(values) != 1:
        raise ValueError(f"Expected one {label}, found {len(values)}")
    return values[0]


def number(text):
    return int(text.replace("$", "").replace(",", "").strip())


def extract(year, html):
    doc = BeautifulSoup(html, "html.parser")
    income = doc.select_one("article#income-statements")
    note = doc.select_one("article#accounting-policies")
    if income is None or note is None:
        raise ValueError("Report sections have changed")
    tables = (cells(table) for table in income.find_all("table"))
    statements = exactly_one((rows for rows in tables if any(r and r[0] == "Total revenue" for r in rows)),
                             "income statement")
    if not any("In millions, except per share amounts" in label for label in statements[0]):
        raise ValueError("Unexpected statement units")
    headers = exactly_one((r for r in statements if r and r[0] == "Year Ended June 30,"), "year header")
    revenue = exactly_one((r for r in statements if r and r[0] == "Total revenue"), "revenue row")
    statement_value = number(revenue[headers.index("2017")])

    # In FY2017 the fiscal year is in the table title. In FY2018 it heads a row group.
    old = "As Reported" if year == 2017 else "As Previously Reported"
    new = "As Adjusted" if year == 2017 else "As Restated"
    candidates = []
    for table in note.find_all("table"):
        rows = cells(table)
        columns = [r for r in rows if old in r and new in r and "New Revenue Standard Adjustment" in r]
        years = [i for i, r in enumerate(rows) if "Year Ended June 30, 2017" in r]
        if not columns or not years:
            continue
        selected = next((r for r in rows[years[0] + 1:] if r and r[0] == "Revenue"), None)
        if selected:
            candidates.append((columns[0], selected))
    columns, row = exactly_one(candidates, "FY2017 revenue reconciliation")
    note_values = {key: number(row[columns.index(key)]) for key in (old, "New Revenue Standard Adjustment", new)}
    if note_values[old] + note_values["New Revenue Standard Adjustment"] != note_values[new]:
        raise ValueError("Revenue reconciliation does not balance")
    return {
        "report_edition": year, "period": "2016-07-01/2017-06-30", "unit": "USD million",
        "source_url": f"https://www.microsoft.com/investor/reports/ar{str(year)[2:]}/index.html",
        "html_sha256": hashlib.sha256(html).hexdigest(),
        "income_statement": statement_value, "note": note_values,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html-dir", type=Path, help="Read local 17.html and 18.html")
    parser.add_argument("--output", type=Path, default=HERE / "microsoft.json")
    args = parser.parse_args()
    result = []
    for year in (2017, 2018):
        short = str(year)[2:]
        if args.html_dir:
            html = (args.html_dir / f"{short}.html").read_bytes()
        else:
            url = f"https://www.microsoft.com/investor/reports/ar{short}/index.html"
            with urlopen(url, timeout=30) as response:
                html = response.read()
        result.append(extract(year, html))
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for row in result:
        print(row["report_edition"], row["income_statement"], row["note"])


if __name__ == "__main__":
    main()
