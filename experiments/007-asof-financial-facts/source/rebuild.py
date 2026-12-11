"""Extract IBM's as-presented annual revenue cells from two pinned issuer PDFs."""

import argparse
import hashlib
import json
import re
import urllib.request
from pathlib import Path

import pymupdf


HERE = Path(__file__).resolve().parent
REPORTS = [
    (2020, 69, "2021-02-23", "0001558370-21-001489",
     "8dbcce274810311cf7d7155ed8daa6a9f06d7c21db558ba09920f8e62f4816f6"),
    (2021, 64, "2022-02-22", "0001558370-22-001584",
     "b4c9b029f57d51bf246d2b4a524729cb6cfd25921ea83ab712a2896fd0ecb39c"),
]


def read_pdf(url, expected_hash, cache):
    path = cache / url.rsplit("/", 1)[1] if cache else None
    if path and path.exists():
        data = path.read_bytes()
    else:
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read(8_000_001)
    if hashlib.sha256(data).hexdigest() != expected_hash:
        raise ValueError(f"Source bytes changed: {url}. Inspect the new document before using it.")
    if path and not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return data


def revenue_cells(year, page, filed, accession, digest, cache):
    url = f"https://www.ibm.com/investor/att/pdf/IBM_Annual_Report_{year}.pdf"
    data = read_pdf(url, digest, cache)
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        text = doc[page - 1].get_text(sort=True)
    if "Consolidated Income Statement" not in text or "($ in millions except per share amounts)" not in text:
        raise ValueError(f"Unexpected table or units in {year}")
    headers = next(line for line in text.splitlines() if "For the year ended December 31:" in line)
    years = re.findall(r"\b20[0-9]{2}\b", headers)
    if years != [str(y) for y in range(year, year - 3, -1)]:
        raise ValueError(f"Unexpected year headers: {headers}")
    if year == 2021 and "Reclassified to reflect discontinued operations presentation." not in text:
        raise ValueError("Discontinued-operations footnote missing")
    line, = [line for line in text.splitlines() if line.strip().startswith("Total revenue ")]
    amounts = re.fullmatch(r"\s*Total revenue\s+[A-Z]\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s*", line)
    if amounts is None:
        raise ValueError(f"Unexpected total revenue cells: {line}")
    archive = f"https://www.sec.gov/Archives/edgar/data/51143/{accession.replace('-', '')}"
    for fiscal_year, amount in zip(years, amounts.groups(), strict=True):
        yield {
            "issuer": "IBM", "concept": "total_revenue", "unit": "USD",
            "start": fiscal_year + "-01-01", "end": fiscal_year + "-12-31",
            "filed": filed, "accession": accession, "form": "10-K",
            "value": str(int(amount.replace(",", "")) * 1_000_000),
            "basis": "pre_kyndryl_separation" if year == 2020 else "kyndryl_discontinued_operations",
            "as_printed_millions": amount, "row_label": "Total revenue",
            "period_label": "For the year ended December 31: " + fiscal_year,
            "source_url": f"{url}#page={page}", "source_sha256": digest,
            "filing_index_url": f"{archive}/{accession}-index.htm",
            "filing_metadata_mirror": f"https://last10k.com/sec-filings/ibm/{accession}.htm",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, help="Keep the pinned issuer PDFs for later offline replays.")
    parser.add_argument("--output", type=Path, default=HERE / "facts.json")
    args = parser.parse_args()
    rows = [row for report in REPORTS for row in revenue_cells(*report, args.cache_dir)]
    args.output.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    print(f"Extracted {len(rows)} annual revenue cells from {len(REPORTS)} IBM reports.")


if __name__ == "__main__":
    main()
