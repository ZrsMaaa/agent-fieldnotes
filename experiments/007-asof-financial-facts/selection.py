"""Compare filing-time and interval selection on a local ledger of statement rows."""

from datetime import date
from decimal import Decimal


def day(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"Expected an ISO calendar date: {value}")
    return parsed


def select(rows, question, *, enforce_cutoff=True, enforce_start=True):
    """Select the most recent primary statement in the supplied ledger by calendar day."""
    fields = ["issuer", "concept", "unit", "end"]
    if enforce_start:
        fields.append("start")
    cutoff = day(question["as_of"])
    if day(question["start"]) > day(question["end"]):
        raise ValueError("Period starts after it ends")
    matches = [row for row in rows
               if all(row[key] == question[key] for key in fields)
               and (not enforce_cutoff or day(row["filed"]) <= cutoff)]
    if not matches:
        return {"status": "no_evidence", "value": None, "evidence": []}
    latest = max(day(row["filed"]) for row in matches)
    matches = [row for row in matches if day(row["filed"]) == latest]
    if not enforce_start:
        # A deterministic end-only baseline: prefer the longest available duration.
        earliest_start = min(row["start"] for row in matches)
        matches = [row for row in matches if row["start"] == earliest_start]
    values = {Decimal(row["value"]) for row in matches}
    matches.sort(key=lambda row: (row["accession"], row["source_url"], row["value"]))
    if len(values) != 1:
        return {"status": "ambiguous", "value": None, "evidence": matches}
    return {"status": "answered", "value": matches[0]["value"], "evidence": matches}
