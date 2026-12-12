"""Submit a reviewer reply or inspect the durable receipt inventory."""

import argparse
import asyncio
import json
from pathlib import Path
import sqlite3

from receipt_store import ReviewReceipts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit", help="record one reply through the workflow")
    submit.add_argument("database", type=Path)
    submit.add_argument("task")
    submit.add_argument("revision", type=int)
    submit.add_argument("role", choices=("amount", "period"))
    submit.add_argument("vote", choices=("pass", "fail"))
    review = commands.add_parser("review", help="check one role against a specific draft and source")
    review.add_argument("database", type=Path)
    review.add_argument("task")
    review.add_argument("revision", type=int)
    review.add_argument("role", choices=("amount", "period"))
    review.add_argument("candidate", type=Path)
    review.add_argument("target", type=Path)
    review.add_argument("evidence", type=Path)
    status = commands.add_parser("status", help="read all draft statuses from an existing database")
    status.add_argument("database", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "status":
            rows = ReviewReceipts(args.database, create=False).status()
        else:
            from review_join import AmountReview, PeriodReview, replay, review_claim

            if args.command == "review":
                try:
                    amount, period = review_claim(
                        args.task, args.revision, json.loads(args.candidate.read_bytes()),
                        json.loads(args.target.read_bytes()), json.loads(args.evidence.read_bytes()),
                    )
                except (OSError, ValueError) as exc:
                    parser.error(f"cannot review draft: {exc}")
                vote = amount if args.role == "amount" else period
            else:
                review_type = AmountReview if args.role == "amount" else PeriodReview
                vote = review_type(task_id=args.task, revision=args.revision, passed=args.vote == "pass")
            rows = asyncio.run(replay([vote], receipt_db=args.database))
    except sqlite3.Error as exc:
        parser.error(f"cannot access receipt database {args.database}: {exc}")

    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
