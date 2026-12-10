"""Normalize the recorded Apple and Microsoft tables into claimcheck evidence."""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(relative):
    return json.loads((HERE / relative).read_text(encoding="utf-8"))


def save(filename, data):
    (HERE / filename).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def cell(identifier, issuer, period, year, amount, row, column):
    return {
        "id": identifier, "issuer": issuer, "metric": "revenue",
        "period": period, "fiscal_year": int(year), "amount": amount.replace(",", ""),
        "unit": "USD million", "row_label": row, "column_label": column,
    }


def main():
    apple = load("../001-financial-tables/results.json")
    table = apple["outputs"]["pymupdf"]
    label = "Total net sales (1)"
    if not table["revenue_row"].startswith(label + " "):
        raise ValueError("Apple total net sales label changed")
    if table["period_header"] != "Three Months Ended Twelve Months Ended":
        raise ValueError("Unexpected Apple reporting periods")
    amounts = table["revenue_row"].removeprefix(label).split()
    dates = [date.strip() for date in table["date_header"].rstrip(",").split(",")]
    cells = []
    for n, (year, date, amount) in enumerate(zip(table["years"], dates, amounts, strict=True)):
        period, heading = ("Q4", "Three Months Ended") if n < 2 else ("FY", "Twelve Months Ended")
        cells.append(cell(f"net-sales-{n + 1}", "AAPL", period, year, amount, label, f"{heading} {date}, {year}"))
    save("apple.json", {"source_url": apple["source"] + "#page=1", "source_sha256": apple["sha256"],
                        "source_locator": "Page 1, Condensed Consolidated Statements of Operations", "cells": cells})

    ms = load("../005-second-issuer/result.json")
    headers, values = ms["raw_header_cells"], ms["raw_revenue_cells"]
    if headers[0] != "Year Ended June 30," or values[0] != "Total revenue":
        raise ValueError("Unexpected Microsoft statement labels")
    cells = [cell(f"revenue-{n}", "MSFT", "FY", year, amount, values[0], f"{headers[0]} {year}")
             for n, (year, amount) in enumerate(zip(headers[1:], values[1:], strict=True), 1)
             if year or amount]
    save("microsoft.json", {"source_url": ms["source_url"], "source_sha256": ms["source_sha256"],
                            "source_locator": "Income Statements, Total revenue", "cells": cells})


if __name__ == "__main__":
    main()
