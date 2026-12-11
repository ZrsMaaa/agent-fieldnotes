"""A durable handoff between a researcher producing revisions and a reviewer.

Publication is the accepted candidate in this database. Each call uses its own
connection. The immutable target and the revision history survive process exits.
"""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3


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


def _record_json(record):
    if not isinstance(record, dict):
        raise ValueError("Targets and candidates must be JSON objects")
    return _json(record)


def _nonnegative_sqlite_integer(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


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

    def submit(self, task_id, expected_revision, candidate):
        """Append to the expected head, or replay the receipt for the same append."""
        if not _nonnegative_sqlite_integer(expected_revision) or expected_revision == 2**63 - 1:
            raise ValueError("expected_revision must be a nonnegative incrementable SQLite integer")
        candidate_json = _record_json(candidate)
        revision = expected_revision + 1
        with self._write() as db:
            target, head, _, decision, _ = _head(db, task_id)
            existing = db.execute("SELECT candidate FROM revisions WHERE task_id = ? AND revision = ?",
                                  (task_id, revision)).fetchone()
            if existing is not None:
                if existing[0] != candidate_json:
                    raise ValueError("A different candidate already occupies this revision")
                return _ticket(task_id, revision, target, existing[0])
            if expected_revision != (head or 0) or decision == "accept":
                raise ValueError("Task is published or the expected revision is no longer current")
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
