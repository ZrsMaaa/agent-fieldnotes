"""Verify a structured financial claim against one cited table cell."""

from decimal import Decimal
from fractions import Fraction
import re
from urllib.parse import urlsplit


UNIT_SCALE = {"USD": 1, "USD million": 10**6, "USD billion": 10**9}
DIMENSIONS = ("issuer", "metric", "fiscal_year", "period")
CELL_FIELDS = ("id", *DIMENSIONS, "amount", "unit", "row_label", "column_label")
DECIMAL_AMOUNT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")


def _object(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _text(record, field):
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _url(record):
    value = _text(record, "source_url")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or any(c.isspace() for c in value):
        raise ValueError("source_url must be an absolute HTTP(S) URL without whitespace")
    return value


def _validate_dimensions(record):
    for field in ("issuer", "metric", "period"):
        _text(record, field)
    year = record.get("fiscal_year")
    if type(year) is not int or not 1 <= year <= 9999:
        raise ValueError("fiscal_year must be an integer from 1 to 9999")


def _fact_value(record):
    _validate_dimensions(record)
    unit = _text(record, "unit")
    if unit not in UNIT_SCALE:
        raise ValueError("unit must be USD, USD million or USD billion")
    token = _text(record, "amount")
    if len(token) > 128 or not DECIMAL_AMOUNT.fullmatch(token):
        raise ValueError("amount must be a decimal string of at most 128 characters")
    value = Decimal(token)
    if abs(value.as_tuple().exponent) > 1000:
        raise ValueError("decimal exponent exceeds the supported range")
    # Fraction preserves every supplied digit during the unit conversion.
    return Fraction(value) * UNIT_SCALE[unit]


def verify(evidence, claim, target=None):
    """Return a JSON-ready verdict; raise ValueError for a malformed input."""
    if target is not None:
        _validate_dimensions(_object(target, "target"))
    source = _url(_object(evidence, "evidence"))
    if not isinstance(evidence.get("cells"), list):
        raise ValueError("cells must be an array")
    indexed = {}
    for cell in evidence["cells"]:
        cell_id = _text(_object(cell, "cell"), "id")
        if cell_id in indexed:
            raise ValueError(f"duplicate evidence cell ID: {cell_id}")
        _text(cell, "row_label")
        _text(cell, "column_label")
        indexed[cell_id] = (cell, _fact_value(cell))

    amount = _fact_value(_object(claim, "claim"))
    citation = claim.get("citation")
    unresolved = {"status": "insufficient_evidence", "mismatches": [], "evidence": None}
    if citation is None:
        return {**unresolved, "reason": "missing_citation"}
    cited_source = _url(_object(citation, "citation"))
    cell_id = _text(citation, "cell_id")
    if cited_source != source:
        return {**unresolved, "reason": "source_not_found"}
    if cell_id not in indexed:
        return {**unresolved, "reason": "cell_not_found"}

    cell, cited_amount = indexed[cell_id]
    mismatches = [field for field in DIMENSIONS if claim[field] != cell[field]]
    if amount != cited_amount:
        mismatches.append("amount")
    if target is not None:
        mismatches.extend(f"target.{field}" for field in DIMENSIONS if claim[field] != target[field])
    return {
        "status": "contradicted" if mismatches else "verified",
        "mismatches": mismatches,
        "evidence": {"source_url": source, **{field: cell[field] for field in CELL_FIELDS}},
    }
