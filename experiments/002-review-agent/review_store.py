"""A durable handoff between a researcher producing revisions and a reviewer.

Publication is the accepted candidate in this database. Each call uses its own
connection. The immutable target and the revision history survive process exits.
"""

from collections.abc import Mapping
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import time


def _json(value):
    """Canonical wire format: UTF-8 JSON, sorted string keys, no extra spaces."""
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        text.encode("utf-8")
        # The encoder silently coerces some non-JSON Python keys and sequences.
        if json.loads(text) != value:
            raise ValueError("Input must round-trip through JSON")
        return text
    except (TypeError, RecursionError) as error:
        raise ValueError("Input must be finite JSON with string object keys") from error


def _ticket(task_id, revision, target_json, candidate_json):
    payload = {"task_id": task_id, "revision": revision,
               "target": json.loads(target_json), "candidate": json.loads(candidate_json)}
    digest = hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()
    return {**payload, "digest": digest}


def _revision_request(task_id, revision, target_json, candidate_json, feedback_json):
    return {"ticket": _ticket(task_id, revision, target_json, candidate_json),
            "feedback": json.loads(feedback_json) if feedback_json is not None else None}


def _claim_returned(db, row, ttl_seconds, not_after_ns, include_expiry):
    now, expires = _lease_window(ttl_seconds, not_after_ns)
    if row is None or expires <= now:
        return None
    task_id, revision, target, candidate, feedback = row
    token = secrets.token_hex(16)
    written = db.execute("""INSERT INTO revision_claims(task_id, revision, token, expires_at_ns)
        VALUES (?, ?, ?, ?) ON CONFLICT(task_id, revision) DO UPDATE
        SET token = excluded.token, expires_at_ns = excluded.expires_at_ns
        WHERE revision_claims.expires_at_ns <= ?""", (task_id, revision, token, expires, now))
    if written.rowcount == 0:
        return None
    job = {**_revision_request(task_id, revision, target, candidate, feedback), "token": token}
    if include_expiry:
        job["expires_at_ns"] = expires
    return job


def _record_json(record):
    if not isinstance(record, dict):
        raise ValueError("Targets and candidates must be JSON objects")
    return _json(record)


def _nonnegative_sqlite_integer(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _lease_window(ttl_seconds, not_after_ns):
    if type(ttl_seconds) not in (int, float) or not 0 < ttl_seconds <= 2**63 - 1:
        raise ValueError("ttl_seconds must be finite and positive")
    if not_after_ns is not None and not _nonnegative_sqlite_integer(not_after_ns):
        raise ValueError("not_after_ns must be a nonnegative SQLite integer")
    now = time.time_ns()
    expires = now + int(ttl_seconds * 1_000_000_000)
    if not now < expires <= 2**63 - 1:
        raise ValueError("The lease deadline must fit in a SQLite integer at nanosecond precision")
    return now, expires if not_after_ns is None else min(expires, not_after_ns)


def _task_id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("task_id must be a nonempty string")
    value.encode("utf-8")
    return value


def _head(db, task_id):
    row = db.execute("""SELECT tasks.target, revisions.revision, revisions.candidate, revisions.decision, revisions.feedback
        FROM tasks LEFT JOIN revisions ON revisions.task_id = tasks.id
        WHERE tasks.id = ? ORDER BY revision DESC LIMIT 1""", (_task_id(task_id),)).fetchone()
    if row is None:
        raise ValueError("Unknown task")
    return row


class ReviewStore:
    def __init__(self, path):
        if not str(path) or str(path) == ":memory:":
            raise ValueError("Use a file-backed database")
        self.path = Path(path).resolve()
        with self._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, target TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS revisions (
                task_id TEXT NOT NULL REFERENCES tasks(id),
                revision INTEGER NOT NULL CHECK(revision > 0),
                candidate TEXT NOT NULL,
                decision TEXT CHECK(decision IN ('accept', 'revise')),
                feedback TEXT,
                PRIMARY KEY(task_id, revision)
            )""")
            if "feedback" not in {row[1] for row in db.execute("PRAGMA table_info(revisions)")}:
                db.execute("ALTER TABLE revisions ADD COLUMN feedback TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS revision_claims (
                task_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                token TEXT NOT NULL,
                expires_at_ns INTEGER NOT NULL,
                PRIMARY KEY(task_id, revision),
                FOREIGN KEY(task_id, revision) REFERENCES revisions(task_id, revision)
            )""")
            # Older workers insert without checking leases. The current owner
            # consumes its lease in the same transaction before inserting.
            db.execute("""CREATE TRIGGER IF NOT EXISTS require_consumed_revision_claim
                BEFORE INSERT ON revisions
                WHEN EXISTS (SELECT 1 FROM revision_claims
                             WHERE task_id = NEW.task_id AND revision = NEW.revision - 1)
                BEGIN
                    SELECT RAISE(ABORT, 'A current claim token is required for this revision');
                END""")

    def _connect(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=30)

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def start(self, task_id, target):
        """Create a task at revision zero. Repeating its original target is safe."""
        _task_id(task_id)
        encoded = _record_json(target)
        with self._write() as db:
            db.execute("INSERT INTO tasks(id, target) VALUES (?, ?) ON CONFLICT(id) DO NOTHING", (task_id, encoded))
            if db.execute("SELECT target FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] != encoded:
                raise ValueError("The task already has a different target")

    def submit(self, task_id, expected_revision, candidate, *, claim_token=None, require_pending=False):
        """Append to the expected head, or replay the receipt for the same append.

        A claimed draft requires its current, unexpired token for a new append.
        A retry of a committed append can still recover the original receipt.
        With require_pending, only replace a still-unreviewed head, even on retry.
        """
        if not _nonnegative_sqlite_integer(expected_revision) or expected_revision == 2**63 - 1:
            raise ValueError("expected_revision must be a nonnegative incrementable SQLite integer")
        candidate_json = _record_json(candidate)
        revision = expected_revision + 1
        with self._write() as db:
            target, head, _, decision, _ = _head(db, task_id)
            if require_pending and (head != expected_revision or decision is not None):
                raise ValueError(f"Cannot replace revision {expected_revision}: it is no longer pending")
            existing = db.execute("SELECT candidate FROM revisions WHERE task_id = ? AND revision = ?",
                                  (task_id, revision)).fetchone()
            if existing is not None:
                if existing[0] != candidate_json:
                    raise ValueError("A different candidate already occupies this revision")
                return _ticket(task_id, revision, target, existing[0])
            if expected_revision != (head or 0) or decision == "accept":
                raise ValueError("Task is published or the expected revision is no longer current")
            lease = db.execute("SELECT token, expires_at_ns FROM revision_claims WHERE task_id = ? AND revision = ?",
                               (task_id, expected_revision)).fetchone()
            if lease is None:
                if claim_token is not None:
                    raise ValueError("This revision has no matching claim")
            else:
                if lease[0] != claim_token or lease[1] <= time.time_ns():
                    raise ValueError("A current claim token is required for this revision")
                db.execute("DELETE FROM revision_claims WHERE task_id = ? AND revision = ?",
                           (task_id, expected_revision))
            db.execute("INSERT INTO revisions(task_id, revision, candidate) VALUES (?, ?, ?)",
                       (task_id, revision, candidate_json))
            return _ticket(task_id, revision, target, candidate_json)

    def decide(self, ticket, decision, *, feedback=None):
        """Record this receipt's decision and optional revision feedback atomically.

        A retry is a duplicate only if both decision and feedback match the
        original. A historical decision without feedback is replayed with None.
        """
        if decision not in ("accept", "revise") or not isinstance(ticket, dict):
            return "invalid"
        task_id = ticket.get("task_id")
        revision = ticket.get("revision")
        if not isinstance(task_id, str) or not _nonnegative_sqlite_integer(revision) or revision == 0:
            return "invalid"
        if feedback is not None and (decision != "revise" or not isinstance(feedback, (str, dict, list))):
            return "invalid"
        try:
            supplied = _json(ticket)
            feedback_json = None if feedback is None else _json(feedback)
        except ValueError:
            return "invalid"
        with self._write() as db:
            row = db.execute("""SELECT tasks.target, revisions.candidate, revisions.decision, revisions.feedback
                FROM revisions JOIN tasks ON tasks.id = revisions.task_id
                WHERE task_id = ? AND revision = ?""", (task_id, revision)).fetchone()
            if row is None or supplied != _json(_ticket(task_id, revision, row[0], row[1])):
                return "invalid"
            if row[2] is not None:
                return "duplicate" if row[2:] == (decision, feedback_json) else "conflict"
            if db.execute("SELECT 1 FROM revisions WHERE task_id = ? AND revision > ? LIMIT 1",
                          (task_id, revision)).fetchone():
                return "stale"
            db.execute("UPDATE revisions SET decision = ?, feedback = ? WHERE task_id = ? AND revision = ?",
                       (decision, feedback_json, task_id, revision))
            return "published" if decision == "accept" else "revise"

    def result(self, task_id):
        """Read the latest revision, with the candidate exposed only after acceptance."""
        with closing(self._connect()) as db:
            _, revision, candidate, decision, _ = _head(db, task_id)
        status = {None: "awaiting_review", "revise": "revise", "accept": "published"}[decision]
        return {"task_id": task_id, "revision": revision or 0,
                "status": status if revision else "awaiting_candidate",
                "published": json.loads(candidate) if decision == "accept" else None}

    def pending(self, task_id):
        """Return the current unreviewed ticket after a producer restart.

        A revision marked ``revise`` deliberately has no pending ticket. The
        next candidate must be submitted against that revision first.
        """
        with closing(self._connect()) as db:
            target, revision, candidate, decision, _ = _head(db, task_id)
        if revision is None or decision is not None:
            return None
        return _ticket(task_id, revision, target, candidate)

    def revision_request(self, task_id):
        """Return the current rejected draft and feedback for a known task, if any."""
        with closing(self._connect()) as db:
            target, revision, candidate, decision, feedback = _head(db, task_id)
        if decision != "revise":
            return None
        return _revision_request(task_id, revision, target, candidate, feedback)

    def claim_revision(self, task_id, expected_revision, *, ttl_seconds=120, not_after_ns=None,
                       include_expiry=False, prepare=None):
        """Claim the current returned draft, or return None if another worker owns it or it changed.

        Submit the replacement with the returned token before the deadline. After
        expiry, a worker must acquire a new token. Reading revision_page or
        revision_request does not acquire or extend the claim. not_after_ns sets
        an optional upper bound in Unix epoch nanoseconds. With include_expiry,
        the receipt includes the expires_at_ns written by this transaction.
        An optional prepare(db, job) can record local dispatch state and enrich
        the job before commit. Raising rolls back both the preparation and claim.
        """
        if not _nonnegative_sqlite_integer(expected_revision):
            raise ValueError("expected_revision must be a nonnegative SQLite integer")
        with self._write() as db:
            target, revision, candidate, decision, feedback = _head(db, task_id)
            row = None
            if revision == expected_revision and decision == "revise":
                row = (task_id, revision, target, candidate, feedback)
            job = _claim_returned(db, row, ttl_seconds, not_after_ns, include_expiry)
            if job is not None and prepare is not None:
                prepare(db, job)
            return job

    def claim_next_revision(self, *, eligible_targets=None, ttl_seconds=120, not_after_ns=None,
                            include_expiry=False):
        """Claim one available returned draft in task-ID order, or return None.

        eligible_targets is an iterable of complete JSON target objects. Match
        their stored canonical form, including any extra fields. None accepts
        every target and an empty iterable accepts none. include_expiry has the
        same receipt format as claim_revision.
        """
        target_filter = ""
        parameters = []
        if eligible_targets is not None:
            if isinstance(eligible_targets, (Mapping, str, bytes)):
                raise ValueError("eligible_targets must be an iterable of target objects")
            # Bind one array of canonical strings, even for more targets than
            # SQLite permits as individual host parameters.
            targets = [_record_json(target) for target in eligible_targets]
            parameters.append(json.dumps(targets, ensure_ascii=False))
            target_filter = "t.target IN (SELECT value FROM json_each(?)) AND"
        with self._write() as db:
            # Drive the lookup in task order so LIMIT can stop at the first
            # available head even in a database without ANALYZE statistics.
            row = db.execute(f"""SELECT t.id, r.revision, t.target, r.candidate, r.feedback
                FROM tasks AS t CROSS JOIN revisions AS r ON r.task_id = t.id
                    AND r.revision = (SELECT MAX(revision) FROM revisions WHERE task_id = t.id)
                WHERE {target_filter} r.decision = 'revise' AND NOT EXISTS (
                        SELECT 1 FROM revision_claims AS c
                        WHERE c.task_id = t.id AND c.revision = r.revision AND c.expires_at_ns > ?
                    )
                ORDER BY t.id LIMIT 1""", (*parameters, time.time_ns())).fetchone()
            return _claim_returned(db, row, ttl_seconds, not_after_ns, include_expiry)

    def renew_revision(self, task_id, expected_revision, token, *, ttl_seconds=120, not_after_ns=None,
                       include_expiry=False):
        """Extend the matching live claim, up to an optional Unix epoch nanosecond deadline.

        A shorter ttl_seconds never shortens an existing claim. An explicit
        not_after_ns caps this renewal, including the existing expiry. With
        include_expiry, success returns the persisted deadline instead of True.
        """
        _task_id(task_id)
        if not _nonnegative_sqlite_integer(expected_revision):
            raise ValueError("expected_revision must be a nonnegative SQLite integer")
        if not isinstance(token, str) or not token:
            return False
        with self._write() as db:
            now, expires = _lease_window(ttl_seconds, not_after_ns)
            if expires <= now:
                return False
            cap = 2**63 - 1 if not_after_ns is None else not_after_ns
            updated = db.execute("""UPDATE revision_claims SET expires_at_ns = min(?, max(expires_at_ns, ?))
                WHERE task_id = ? AND revision = ? AND token = ? AND expires_at_ns > ?""",
                (cap, expires, task_id, expected_revision, token, now))
            if updated.rowcount == 0:
                return False
            if include_expiry:
                return db.execute("SELECT expires_at_ns FROM revision_claims WHERE task_id = ? AND revision = ?",
                                  (task_id, expected_revision)).fetchone()[0]
            return True

    def pending_page(self, *, after=None, limit=100):
        """Return current pending tickets in task-ID order, strictly after the cursor.

        Reading does not claim a ticket. Start another pass from None to discover
        work added for a task whose ID this pass has already visited.
        """
        return [_ticket(*row[:4]) for row in self._page(None, after, limit)]

    def revision_page(self, *, after=None, limit=100):
        """Return current drafts awaiting revision, with the original ticket and feedback.

        Feedback is None for decisions recorded without it. Submit a replacement
        against the returned ticket's revision. Pagination follows pending_page.
        """
        return [_revision_request(*row) for row in self._page("revise", after, limit)]

    def _page(self, decision, after, limit):
        if not _nonnegative_sqlite_integer(limit) or limit == 0:
            raise ValueError("limit must be a positive SQLite integer")
        cursor = "" if after is None else _task_id(after)
        with closing(self._connect()) as db:
            return db.execute("""SELECT t.id, r.revision, t.target, r.candidate, r.feedback
                FROM tasks AS t JOIN revisions AS r ON r.task_id = t.id
                WHERE t.id > ? AND r.revision = (
                    SELECT MAX(revision) FROM revisions WHERE task_id = t.id
                ) AND r.decision IS ?
                ORDER BY t.id LIMIT ?""", (cursor, decision, limit)).fetchall()
