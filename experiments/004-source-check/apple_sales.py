"""Reproduce FY2024 and FY2023 net sales using the issuer's three earnings releases."""

import argparse
import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader


HERE = Path(__file__).resolve().parent
NEWSROOM = "https://www.apple.com/newsroom/"
RELEASES = {
    2023: "2023/11/apple-reports-fourth-quarter-results/",
    2024: "2024/10/apple-reports-fourth-quarter-results/",
    2025: "2025/10/apple-reports-fourth-quarter-results/",
}
DATES = re.compile(r"(September) (\d{1,2}), (20\d\d)")


def read_artifact(url, path, offline):
    if not path.exists():
        if offline:
            raise FileNotFoundError(f"Run once online to cache {path.name}")
        response = requests.get(url, timeout=25)
        response.raise_for_status()
        if urlsplit(response.url).hostname != "www.apple.com":
            raise ValueError(f"Unexpected source host: {response.url}")
        path.write_bytes(response.content)
    return path.read_bytes()


def record(year, relative_url, cache_dir, offline):
    release_url = urljoin(NEWSROOM, relative_url)
    page = read_artifact(release_url, cache_dir / f"release-{year}.html", offline)
    soup = BeautifulSoup(page, "html.parser")
    urls = {urljoin(release_url, link["href"]) for link in soup.select("a[href]")
            if "consolidated_financial_statements.pdf" in link["href"].lower()}
    if len(urls) != 1:
        raise ValueError(f"Expected one financial statements PDF in the FY{year} press release")
    pdf_url = urls.pop()
    if urlsplit(pdf_url).hostname != "www.apple.com":
        raise ValueError(f"Unexpected PDF host: {pdf_url}")
    pdf = read_artifact(pdf_url, cache_dir / f"fy{str(year)[2:]}.pdf", offline)
    text = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    normalized = " ".join(text.split())
    name = "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
    if (name + " (Unaudited) (In millions," not in normalized
            or "Three Months Ended Twelve Months Ended" not in normalized):
        raise ValueError(f"Review the FY{year} statement headings before using its columns")
    dates = [date(int(y), 9, int(d)).isoformat() for _, d, y in DATES.findall(normalized.split("Net sales:")[0])]
    if len(dates) != 4 or dates[:2] != dates[2:]:
        raise ValueError(f"Unexpected reporting dates: {dates}")
    if not dates[2].startswith(str(year)) or not dates[3].startswith(str(year - 1)):
        raise ValueError(f"Unexpected report year: {dates}")
    row = re.search(r"(Total\s+net\s+sal\s*es\s*\(1\))\s+([\d,\s]+?)\s+Cost of sales:", text)
    if not row:
        raise ValueError(f"Cannot locate an unambiguous total net sales row in FY{year}")
    values = [int(v.replace(",", "")) for v in row[2].split()]
    if len(values) != 4:
        raise ValueError(f"Unexpected net sales row: {row[0]}")
    return {
        "year": year, "release_url": release_url, "pdf_url": pdf_url + "#page=1",
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(), "page": 1, "table": name,
        "unaudited": True, "metric": "Total net sales", "unit": "USD millions",
        "column_groups": ["Three Months Ended", "Twelve Months Ended"],
        "period_ends": dates, "raw_label": row[1], "table_order_values": values,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Require local source files")
    parser.add_argument("--cache-dir", type=Path, default=HERE / ".cache")
    parser.add_argument("--output", type=Path, default=HERE / "result.json")
    args = parser.parse_args()
    if not args.offline:
        args.cache_dir.mkdir(parents=True, exist_ok=True)
    statements = [record(year, url, args.cache_dir, args.offline) for year, url in RELEASES.items()]
    prior, target, following = statements
    annual = target["table_order_values"][2:]
    for position, other, other_position in [(3, prior, 2), (2, following, 3)]:
        for field in ["period_ends", "table_order_values"]:
            if target[field][position] != other[field][other_position]:
                raise ValueError(f"Cross-release disagreement in {field}")
    change = (Decimal(annual[0]) / annual[1] - 1) * 100
    result = {
        "issuer": "Apple Inc.", "source_kind": "issuer quarterly earnings materials",
        "tools": {name: version(name) for name in ["requests", "beautifulsoup4", "pypdf"]},
        "source_statements": statements, "annual_usd_millions_fy2024_fy2023": annual,
        "annual_period_end_dates_fy2024_fy2023": target["period_ends"][2:],
        "computed_growth_percent_rounded": str(round(change, 2)),
        "cross_checks": ["FY2023 value and date match the FY2023 release",
                         "FY2024 value and date match the comparative column in the FY2025 release"],
    }
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"FY2024/FY2023 net sales in USD millions: {annual}, change {change:.2f}%")


if __name__ == "__main__":
    main()
