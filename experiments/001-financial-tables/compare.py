"""Compare two PDF text extractors on Apple's FY2024 operating statement."""

import json
import re
from importlib.metadata import version
from pathlib import Path

import pdfplumber
import pymupdf

from fetch import PATH, SHA256, URL, verify


def extract_fields(text):
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    period_line = next(line for line in lines if "Three Months Ended" in line)
    date_line = lines[lines.index(period_line) + 1]
    years = lines[lines.index(period_line) + 2].split()
    units = next(line for line in lines if "In millions" in line)
    row = next(line for line in lines if line.startswith("Total net sales (1)"))
    values = [int(number.replace(",", "")) for number in re.findall(r"\b\d{1,3}(?:,\d{3})+\b", row)]
    if (period_line != "Three Months Ended Twelve Months Ended"
        or years != ["2024", "2023", "2024", "2023"]
        or date_line != "September 28, September 30, September 28, September 30,"
        or len(values) != 4):
        raise ValueError("Unexpected headers or row shape. Inspect the source page.")
    return {
        "period_header": period_line,
        "date_header": date_line,
        "years": years,
        "unit_header": units,
        "revenue_row": row,
        "first_services_line": next(line for line in lines if line.startswith("Services ")),
        "first_numeric_cell": values[0],
        "annual_usd_millions": {"FY2024": values[2], "FY2023": values[3]},
    }


def main():
    verify(PATH.read_bytes())
    with pymupdf.open(PATH) as document:
        ordered_text = document[0].get_text("text", sort=True)
    with pdfplumber.open(PATH) as document:
        plain_text = document.pages[0].extract_text()
    outputs = {
        "pymupdf": extract_fields(ordered_text),
        "pdfplumber": extract_fields(plain_text),
    }
    for result in outputs.values():
        assert result["annual_usd_millions"] == {"FY2024": 391035, "FY2023": 383285}
        assert result["first_numeric_cell"] == 94930
    report = {
        "source": URL, "sha256": SHA256, "page": 1,
        "versions": {name: version(name) for name in ("PyMuPDF", "pdfplumber")},
        "outputs": outputs,
    }
    data = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    Path(__file__).with_name("results.json").write_text(data, encoding="utf-8")
    print(data)


if __name__ == "__main__":
    main()
