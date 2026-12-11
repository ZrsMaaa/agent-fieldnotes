"""Check that future filings cannot change TTM results for an earlier decision date."""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import date
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path

from edgar.entity.parser import EntityFactsParser
from edgar.exceptions import ValidationError


FIXTURE_HASHES = {
    "elf": "ed8da4174434e54f8d4d279178bf72786153aa32f5ea935a3d31ea37fe642828",
    "lpa": "f8acc217ecb7150867e2fa707ac49ad96788c580fb565418267b84b66e8c2c63",
    "ma": "eec2f64179fe268380a6f9f4b5e3da53a9c1c5adb988aa31cc40c8372c0d8899",
    "snow": "d6c295ab77f0210364a9eed4cfabc67f8ad482040646a6293c2937391952e10d",
}
CUTOFFS = {
    "elf": ("2025-03-31", "2026-05-20", "2026-05-21", "2026-08-06"),
    "lpa": ("2024-04-26", "2025-04-01", "2025-04-02"),
    "ma": ("2022-10-26", "2022-10-27", "2023-02-16", "2023-02-17", "2026-10-29"),
    "snow": ("2025-03-20", "2025-03-21", "2025-05-29", "2025-05-30"),
}
METRICS = ("revenue", "net_income", "diluted_eps")
BASELINE = {
    ("revenue", "ok"): 13, ("revenue", "ValidationError"): 3,
    ("net_income", "ok"): 13, ("net_income", "ValidationError"): 3,
    ("diluted_eps", "ok"): 5, ("diluted_eps", "ValidationError"): 8,
    ("diluted_eps", "KeyError"): 3,
}


def keep_filed_rows(company, cutoff):
    """Remove future and undated rows from raw JSON before invoking the parser."""
    known = deepcopy(company)
    for taxonomy in known["facts"].values():
        for concept in taxonomy.values():
            for unit, records in concept["units"].items():
                concept["units"][unit] = [
                    row for row in records if row.get("filed") and date.fromisoformat(row["filed"]) <= cutoff
                ]
    return known


def outcome(company, metric_name, cutoff, *, supply_cutoff=True):
    arguments = {"filed_by": cutoff} if supply_cutoff else {}
    try:
        if metric_name == "revenue":
            metric = company.get_ttm_revenue(**arguments)
        elif metric_name == "net_income":
            metric = company.get_ttm_net_income(**arguments)
        else:
            metric = company.get_ttm("EarningsPerShareDiluted", **arguments)
    except (KeyError, ValidationError) as error:
        return {"status": type(error).__name__}

    evidence = []
    for fact in metric.period_facts:
        if fact.filing_date is None or fact.filing_date > cutoff:
            raise ValueError(f"{metric.concept}: invalid filing date {fact.filing_date} at {cutoff}")
        evidence.append((fact.concept, fact.unit, fact.period_start, fact.period_end, fact.filing_date,
                         fact.accession, fact.form_type, fact.value, fact.calculation_context))
    if not evidence:
        raise ValueError(f"{metric.concept}: empty period_facts at {cutoff}")
    return {"status": "ok", "concept": metric.concept, "unit": metric.unit, "end": metric.as_of_date,
            "value": metric.value, "periods": metric.periods, "evidence": evidence}


def run(directory):
    counts = Counter()
    changed_exceptions = set()
    print(f"edgartools {version('edgartools')}")
    for issuer, days in CUTOFFS.items():
        path = directory / f"{issuer}_facts.json"
        data = path.read_bytes()
        if sha256(data).hexdigest() != FIXTURE_HASHES[issuer]:
            raise ValueError(f"SHA-256 mismatch for {path}")
        snapshot = json.loads(data)
        full = EntityFactsParser.parse_company_facts(snapshot)
        for day in days:
            cutoff = date.fromisoformat(day)
            trimmed = EntityFactsParser.parse_company_facts(keep_filed_rows(snapshot, cutoff))
            for metric in METRICS:
                original = outcome(full, metric, cutoff)
                physical = outcome(trimmed, metric, cutoff)
                if original != physical:
                    raise ValueError(f"{issuer} {day} {metric}\nfull: {original}\ntrimmed: {physical}")
                # Independent control: remove the keyword once future rows are physically absent.
                ordinary = outcome(trimmed, metric, cutoff, supply_cutoff=False)
                if ordinary != physical:
                    if "ok" in (ordinary["status"], physical["status"]):
                        raise ValueError(f"{issuer} {day} {metric}\ntrimmed: {physical}\nordinary: {ordinary}")
                    changed_exceptions.add((issuer, day, metric, physical["status"], ordinary["status"]))
                counts[metric, original["status"]] += 1
                print(issuer.upper(), day, metric, original["status"], ordinary["status"], original.get("value", ""))
    if counts != BASELINE:
        raise ValueError(f"Outcome counts changed: {dict(counts)} (baseline: {BASELINE})")
    expected_changes = {("lpa", day, metric, "ValidationError", "KeyError")
                        for day in CUTOFFS["lpa"] for metric in ("revenue", "net_income")}
    if changed_exceptions != expected_changes:
        raise ValueError(f"Unexpected exception changes without filed_by: {changed_exceptions}")
    print(f"{sum(counts.values())} comparisons matched ({sum(counts[m, 'ok'] for m in METRICS)} values).")
    print(f"Omitting filed_by on the trimmed input changed {len(changed_exceptions)} exception classes.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Directory containing the four pinned *_facts.json files")
    run(parser.parse_args().directory)
