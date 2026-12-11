"""Reconstruct the Apple duration controls from the issuer's public releases."""

import argparse
import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import urlopen

import pymupdf
from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parent
Q4 = "https://www.apple.com/newsroom/2023/11/apple-reports-fourth-quarter-results/"
Q1 = "https://www.apple.com/newsroom/2024/02/apple-reports-first-quarter-results/"
Q2 = "https://www.apple.com/newsroom/2024/05/apple-reports-second-quarter-results/"


def get(url, key, cache, offline):
    path = cache / key if cache else None
    if path and path.exists():
        return path.read_bytes()
    if offline:
        raise ValueError(f"Missing cached source: {key}")
    with urlopen(url, timeout=30) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError(f"Unexpected source size: {key}")
    if path:
        path.write_bytes(data)
    return data


def release(url, key, published, end_text, cache, offline):
    page = BeautifulSoup(get(url, f"{key}.html", cache, offline), "html.parser")
    text = " ".join(page.stripped_strings)
    if published not in text or f"quarter ended {end_text}" not in text:
        raise ValueError(f"{key}: unexpected release date or period end")
    href, = [a["href"] for a in page.select("a[href]") if "consolidated_financial_statements.pdf" in a["href"].lower()]
    return urljoin(url, href)


def read_statement(url, key, headings, dates, years, cache, offline):
    data = get(url, f"{key}.pdf", cache, offline)
    with pymupdf.open(stream=data, filetype="pdf") as document:
        lines = [" ".join(s.split()) for s in document[0].get_text("text", sort=True).splitlines() if s.strip()]
    if not any("STATEMENTS OF OPERATIONS" in line for line in lines) or not any("In millions," in line for line in lines):
        raise ValueError(f"{key}: unexpected table or unit")
    header = lines.index(headings)
    if lines[header + 1:header + 3] != [dates, years]:
        raise ValueError(f"{key}: unexpected date or year ordering")
    prefix = "Total net sales (1) "
    row, = [line[len(prefix):] for line in lines if line.startswith(prefix)]
    cells = row.split()
    if len(cells) != len(years.split()) or not all(re.fullmatch(r"\d{1,3}(?:,\d{3})+", c) for c in cells):
        raise ValueError(f"{key}: unexpected total net sales column shape")
    return [c.replace(",", "") for c in cells], hashlib.sha256(data).hexdigest()


def build(cache, offline):
    # Apple fiscal quarters use weeks. Verify the exact previous quarter ends before deriving inclusive starts.
    release(Q4, "prior-fy", "November 2, 2023", "September 30, 2023", cache, offline)
    first_pdf = release(Q1, "q1", "February 1, 2024", "December 30, 2023", cache, offline)
    second_pdf = release(Q2, "q2", "May 2, 2024", "March 30, 2024", cache, offline)
    first, first_digest = read_statement(first_pdf, "q1", "Three Months Ended", "December 30, December 31,",
                                         "2023 2022", cache, offline)
    second, second_digest = read_statement(second_pdf, "q2", "Three Months Ended Six Months Ended",
                                            "March 30, April 1, March 30, April 1,", "2024 2023 2024 2023", cache, offline)
    if int(first[0]) + int(second[0]) != int(second[2]):
        raise ValueError("Reported Q1 plus Q2 does not reconcile with reported first-half net sales")

    start_fy = (date(2023, 9, 30) + timedelta(days=1)).isoformat()
    start_q2 = (date(2023, 12, 30) + timedelta(days=1)).isoformat()
    records = []
    specs = [
        ("Q1", first[0], start_fy, "2023-12-30", "2024-02-01", Q1, first_pdf, first_digest, 1),
        ("Q2", second[0], start_q2, "2024-03-30", "2024-05-02", Q2, second_pdf, second_digest, 1),
        ("H1", second[2], start_fy, "2024-03-30", "2024-05-02", Q2, second_pdf, second_digest, 3),
    ]
    for period, value, start, end, published, announcement, pdf, digest, column in specs:
        records.append({
            "issuer": "AAPL", "concept": "Total net sales", "unit": "USD million", "start": start,
            "end": end, "filed": published, "accession": f"apple-fy2024-{'q1' if period == 'Q1' else 'q2'}-earnings-release",
            "form": "Issuer earnings release", "value": value, "period": period,
            "source_url": pdf + "#page=1", "announcement_url": announcement, "source_sha256": digest,
            "source_locator": f"Physical page 1, Total net sales (1), numeric column {column} from left",
        })
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, help="Store the five source documents outside the repository")
    parser.add_argument("--offline", action="store_true", help="Read existing cache without fetching")
    parser.add_argument("--output", type=Path, default=ROOT / "records.json")
    args = parser.parse_args()
    if args.cache:
        args.cache.mkdir(parents=True, exist_ok=True)
    if args.offline and not args.cache:
        parser.error("--offline requires --cache")
    result = build(args.cache, args.offline)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for item in result:
        print(item["period"], item["start"], item["end"], item["filed"], item["value"])
