"""Command-line interface for the offline claim checker."""

import argparse
import json
from pathlib import Path

from . import verify


EXIT_CODES = {"verified": 0, "contradicted": 1, "insufficient_evidence": 2, "invalid_input": 3}


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _invalid_number(token):
    raise ValueError(f"{token} is not a JSON number")


def _read(path):
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=_unique_keys, parse_constant=_invalid_number)
    except (ValueError, OSError, RecursionError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main():
    parser = _Parser(prog="python -m claimcheck", description="Check a claim against a local table cell; print the verdict as JSON.")
    parser.add_argument("--evidence", type=Path, required=True, help="JSON document containing the source and cells")
    parser.add_argument("--claim", type=Path, required=True, help="JSON document containing one cited financial claim")
    parser.add_argument("--target", type=Path, help="JSON document specifying the requested issuer, metric, year and period")
    try:
        args = parser.parse_args()
        target = _read(args.target) if args.target else None
        if args.target and target is None:
            raise ValueError("target must be an object")
        result = verify(_read(args.evidence), _read(args.claim), target)
    except ValueError as exc:
        result = {"status": "invalid_input", "error": str(exc)}
    print(json.dumps(result, allow_nan=False))
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
