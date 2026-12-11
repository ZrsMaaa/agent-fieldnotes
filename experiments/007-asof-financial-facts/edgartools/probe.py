"""Replay two different 20-F values for the same fiscal year-end in edgartools."""

import argparse
from copy import deepcopy
from datetime import date
import hashlib
from importlib.metadata import version
import json
from pathlib import Path

from edgar.entity.parser import EntityFactsParser


FIXTURE = Path(__file__).with_name("lpa_other_current_assets.json")
UPSTREAM_SHA256 = "f8acc217ecb7150867e2fa707ac49ad96788c580fb565418267b84b66e8c2c63"
CONCEPT = "ifrs-full:OtherCurrentAssets"
YEAR_END = "2023-12-31"
CUTOFFS = (
    ("2024-04-25", [], None),
    ("2024-04-26", [3443518], 3443518),
    ("2025-04-01", [3443518], 3443518),
    ("2025-04-02", [2791593, 3443518], 2791593),
)


def concept_fixture(company):
    """Preserve the original issuer metadata, concept metadata and all unit records."""
    return {
        "cik": company["cik"],
        "entityName": company["entityName"],
        "facts": {"ifrs-full": {"OtherCurrentAssets": company["facts"]["ifrs-full"]["OtherCurrentAssets"]}},
    }


def exact_period(facts, cutoff):
    return (facts.query().by_concept(CONCEPT, exact=True)
            .date_range(YEAR_END, YEAR_END).as_of(date.fromisoformat(cutoff)))


def one_value(rows):
    return rows[0].value if rows else None


def replay(company, *, reverse):
    data = deepcopy(company)
    if reverse:
        data["facts"]["ifrs-full"]["OtherCurrentAssets"]["units"]["USD"].reverse()
    facts = EntityFactsParser.parse_company_facts(data)
    for cutoff, visible, latest_filed in CUTOFFS:
        eligible = sorted(row.value for row in exact_period(facts, cutoff).execute())
        instant = one_value(exact_period(facts, cutoff).latest_instant().execute())
        filed = one_value(exact_period(facts, cutoff).latest(1))
        assert eligible == visible, (cutoff, eligible)
        assert filed == latest_filed, (cutoff, filed)
        expected_instant = 3443518 if cutoff == "2025-04-02" and not reverse else latest_filed
        assert instant == expected_instant, (cutoff, instant)
        print(f"{'reversed' if reverse else 'upstream':8} {cutoff}  {str(eligible):20} {str(instant):10} {filed}")

    # Keep the 2024 economic period when the question asks for the latest balance.
    all_periods = facts.query().by_concept(CONCEPT, exact=True).as_of(date(2025, 4, 2)).execute()
    newest_end = max(row.period_end for row in all_periods)
    at_newest_end = [row for row in all_periods if row.period_end == newest_end]
    newest_filed = max(row.filing_date for row in at_newest_end)
    selected = {row.value for row in at_newest_end if row.filing_date == newest_filed}
    assert (newest_end, selected) == (date(2024, 12, 31), {2769109})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, help="Optional full LPA fixture from the pinned edgartools tag")
    args = parser.parse_args()
    company = json.loads(FIXTURE.read_bytes())
    if args.upstream:
        raw = args.upstream.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == UPSTREAM_SHA256
        assert concept_fixture(json.loads(raw)) == company
    print(f"edgartools {version('edgartools')}")
    print("order    filed-by    eligible values       instant    latest filed")
    for reverse in (False, True):
        replay(company, reverse=reverse)
