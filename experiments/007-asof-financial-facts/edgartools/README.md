# Two filing dates for one fiscal year-end in edgartools

What value does a financial agent retrieve for Logistic Properties of the Americas' other current assets at December 31, 2023? The company's 20-F filed April 26, 2024 reports a USD fact of 3,443,518. The 20-F filed April 2, 2025 reports 2,791,593 for the same date and tag. Both rows are in edgartools' own companyfacts fixture. These are tagged values for `ifrs-full:OtherCurrentAssets`. A difference between comparative amounts alone does not establish the accounting reason. [2023 20-F filing index](https://www.sec.gov/Archives/edgar/data/1997711/000149315224016772/0001493152-24-016772-index.htm) · [2024 20-F filing index](https://www.sec.gov/Archives/edgar/data/1997711/000199771125000030/0001997711-25-000030-index.htm) · [Upstream fixture](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity/lpa_facts.json)

The experiment fixes the concept, currency and economic period, varies the decision date, and calls the released Python API. It repeats the same queries after reversing the source's USD records. This changes their order and preserves their values, dates and accessions. Each query starts from a new `FactQuery`.

| Decision date | Visible USD values | `latest_instant()`, source order | `latest_instant()`, reversed | `latest(1)`, either order |
| --- | --- | ---: | ---: | ---: |
| 2024-04-25 | none | none | none | none |
| 2024-04-26 | 3,443,518 | 3,443,518 | 3,443,518 | 3,443,518 |
| 2025-04-01 | 3,443,518 | 3,443,518 | 3,443,518 | 3,443,518 |
| 2025-04-02 | 3,443,518 and 2,791,593 | 3,443,518 | 2,791,593 | 2,791,593 |

### How to interpret the result

`FactQuery.as_of(day)` enforces an inclusive filing-date cutoff. On the later filing date both observations are eligible. `latest_instant()` then retains the first fact encountered at the greatest period end per concept. An equal period end leaves the first selection in place. The API reference describes a most-recent instant. The project's own design notes identify the period-end rule and lack of a general revision policy. This experiment measures a documented limitation with real rows. [Query implementation](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/edgar/entity/query.py#L412-L434) · [API reference](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/docs/api/entity-facts-reference.md#L437-L443) · [Duplicate handling design notes](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/edgar/entity/.docs/design/duplicate-fact-handling.md#L12-L42)

For an **exact-period, latest-filed** question, apply the cutoff, filter to the specified period and unit, then compare the filing dates. In this single-currency fixture the latest eligible date has one candidate, so `latest(1)` is sufficient. In a **latest balance** question, choose the greatest eligible economic period end first and then select the newest filing for that period. The probe checks the second rule against the full four-row concept. On April 2, 2025 it selects December 31, 2024 and USD 2,769,109. When equally recent filings disagree, keep the candidates and inspect their contexts. This day-level exercise does not resolve intraday availability. [Filing-date sort in latest](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/edgar/entity/query.py#L613-L626)

### Snowflake TTM revenue as a control

The TTM interface uses different parameter names for the two dates. Its `as_of` bounds the reporting period and its keyword `filed_by` restricts filing dates. The probe holds the reporting-period limit at April 30, 2025 for every call to `EntityFacts.get_ttm_revenue`. Snowflake's April quarter appears in the upstream fixture with a May 30 filing date. [Snowflake fixture](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity/snow_facts.json) · [Related issue](https://github.com/dgunning/edgartools/issues/1699) · [Upstream implementation PR](https://github.com/dgunning/edgartools/pull/1926)

| Filing cutoff | Last quarter included | Latest filing date among the four quarter facts | TTM revenue, USD |
| --- | --- | --- | ---: |
| Omitted | 2025-04-30 | 2025-05-30 | 3,839,761,000 |
| 2025-04-30 | 2025-01-31 | 2025-03-21 | 3,626,396,000 |
| 2025-05-29 | 2025-01-31 | 2025-03-21 | 3,626,396,000 |
| 2025-05-30 | 2025-04-30 | 2025-05-30 | 3,839,761,000 |

An agent asked for trailing revenue **as known on April 30 from filings** should supply the filing cutoff. Omitting it answers a retrospective reporting-period question with a different four-quarter window. The USD 213,365,000 difference is expected under these two contracts.

### Replay

Use a Python environment with edgartools 6.6.0. After installing the dependency, the probe runs offline from this directory.

```shell
python -m pip install edgartools==6.6.0
python probe.py
```

`lpa_other_current_assets.json` retains the upstream issuer metadata and the complete concept, including every USD record. The optional check below compares the complete upstream file's SHA-256 and the extracted concept with the bundled copy.

```shell
curl -fL https://raw.githubusercontent.com/dgunning/edgartools/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity/lpa_facts.json -o lpa_facts.json
python probe.py --upstream lpa_facts.json
```

To replay the independent TTM control, download the pinned full fixture once. The script checks its SHA-256 and then runs offline.

```shell
curl -fL https://raw.githubusercontent.com/dgunning/edgartools/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity/snow_facts.json -o snow_facts.json
python snow_ttm.py snow_facts.json
```

### Can deleting future filings change the answer?

`cutoff_equivalence.py` compares two inputs to the same public TTM methods with the same inclusive `filed_by` date. One input contains the full snapshot. For the other, the script removes every future or undated SEC record **before parsing**, across all concepts and units. This tests whether later records influence concept selection, derived quarters or the filed annual EPS value. Agreement tests the cutoff behavior; independent accounting validation would require checking the underlying statements.

We used **16 issuer–date pairs in total** across e.l.f. Beauty (4), Logistic Properties of the Americas (3), Mastercard (5) and Snowflake (4). Each pair runs TTM revenue, net income and diluted EPS. For successful calls the script compares the selected concept, unit, amount, window end, fiscal-period labels and the returned evidence, including accessions, amounts, dates and derivation method. Every evidence row must carry a filing date on or before the cutoff. For expected failures it compares the exception class; error messages can differ. A hash mismatch, unexpected exception, value or evidence mismatch, or change from the baseline outcome counts exits nonzero.

| Metric | Matching values | Matching `ValidationError` | Matching `KeyError` |
| --- | ---: | ---: | ---: |
| Revenue | 13 | 3 | 0 |
| Net income | 13 | 3 | 0 |
| Diluted EPS | 5 | 8 | 3 |
| Total | 31 | 14 | 3 |

We also remove the `filed_by` argument on the physically trimmed input. All 31 values and their evidence still match. Of the 17 outcomes without a value, 11 retain the same exception class. The other six are LPA revenue and net income across three dates. They raise `ValidationError` with the keyword and `KeyError` without it. The wrapper has an explicit error branch for insufficient quarters when a filing cutoff is supplied. The replay checks the identities of all six cases. [Wrapper implementation](https://github.com/dgunning/edgartools/blob/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/edgar/entity/entity_facts.py#L2017-L2043)

Download the four pinned files once, then run the probe offline. It validates the full SHA-256 of each input, listed in `FIXTURE_HASHES`. The command below uses a POSIX shell. [Individual fixture downloads](https://github.com/dgunning/edgartools/tree/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity) · [Cutoffs and hashes](cutoff_equivalence.py)

```sh
mkdir -p /tmp/edgartools-cutoff
base=https://raw.githubusercontent.com/dgunning/edgartools/2127f351dbe4fba2d23ed405d7f3388c1f8a08d8/tests/fixtures/entity
for issuer in elf lpa ma snow; do
  curl -fL "$base/${issuer}_facts.json" -o "/tmp/edgartools-cutoff/${issuer}_facts.json" || exit 1
done
python cutoff_equivalence.py /tmp/edgartools-cutoff
```
