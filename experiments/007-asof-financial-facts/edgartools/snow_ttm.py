"""Contrast the reporting period and filing date cutoffs on Snowflake's SEC facts."""

import argparse
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from edgar.entity.parser import EntityFactsParser


EXPECTED_SHA256 = "d6c295ab77f0210364a9eed4cfabc67f8ad482040646a6293c2937391952e10d"
CASES = (
    ("2025-04-30", None, "2025-04-30", "2025-05-30", 3839761000),
    ("2025-04-30", "2025-04-30", "2025-01-31", "2025-03-21", 3626396000),
    ("2025-04-30", "2025-05-29", "2025-01-31", "2025-03-21", 3626396000),
    ("2025-04-30", "2025-05-30", "2025-04-30", "2025-05-30", 3839761000),
)


def replay(path):
    source = path.read_bytes()
    assert sha256(source).hexdigest() == EXPECTED_SHA256, "Expected the v6.6.0 snow_facts.json fixture"
    company = EntityFactsParser.parse_company_facts(json.loads(source))
    for period_limit, filed_limit, period_end, most_recent_filing, expected_value in CASES:
        metric = company.get_ttm_revenue(as_of=period_limit, filed_by=filed_limit)
        filing_dates = [fact.filing_date for fact in metric.period_facts]
        assert metric.as_of_date.isoformat() == period_end
        assert max(filing_dates).isoformat() == most_recent_filing
        assert len(filing_dates) == 4 and metric.value == expected_value
        if filed_limit:
            assert all(day <= date.fromisoformat(filed_limit) for day in filing_dates)
        print(period_limit, filed_limit, period_end, most_recent_filing, int(metric.value))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    replay(parser.parse_args().fixture)
