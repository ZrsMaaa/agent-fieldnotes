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
    status = commands.add_parser("status", help="read all draft statuses from an existing database")
    status.add_argument("database", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "status":
            rows = ReviewReceipts(args.database, create=False).status()
        else:
            from review_join import AmountReview, PeriodReview, replay

            review_type = AmountReview if args.role == "amount" else PeriodReview
            review = review_type(task_id=args.task, revision=args.revision, passed=args.vote == "pass")
            rows = asyncio.run(replay([review], receipt_db=args.database))
    except sqlite3.Error as exc:
        parser.error(f"cannot access receipt database {args.database}: {exc}")

    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
