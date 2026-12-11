"""Persist model-call intent before dispatch and the answer before revision submission."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import secrets
import sqlite3

from review_store import _json, _nonnegative_sqlite_integer, _task_id


class MissingOriginalEvidence(ValueError):
    """The database contains neither a snapshot nor a recorded researcher request."""


class UncertainModelCall(RuntimeError):
    def __init__(self, task_id, revision, attempt):
        self.attempt = attempt
        super().__init__(
            f"Model call for {task_id!r} revision {revision} has no recorded answer. "
            f"Reconcile attempt {attempt} with the provider, or pass retry_attempt={attempt!r} "
            "to authorize another call that may repeat the work."
        )


def _key(task_id, revision):
    if not _nonnegative_sqlite_integer(revision) or revision == 0:
        raise ValueError("revision must identify a positive SQLite revision")
    return _task_id(task_id), revision


def _ensure_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS model_revision_calls (
        task_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision > 0),
        request TEXT NOT NULL, attempt TEXT NOT NULL, answer TEXT,
        PRIMARY KEY(task_id, revision)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS model_task_evidence (
        task_id TEXT PRIMARY KEY, evidence TEXT NOT NULL
    )""")


class ModelCallJournal:
    """One researcher operation per source revision in a file-backed review database.

    The request describes the endpoint, model, settings and complete input. Store
    only the request descriptor, never transport credentials. A NULL answer means
    the provider outcome is unknown, including a crash before sending the call.
    """

    def __init__(self, path):
        if not str(path) or str(path) == ":memory:":
            raise ValueError("Use a file-backed database")
        self.path = Path(path).resolve()

    @contextmanager
    def _write(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def begin(self, task_id, revision, request, *, retry_attempt=None):
        """Return a new dispatch attempt or the durable answer for this exact request."""
        with self._write() as db:
            return self.begin_in(db, task_id, revision, request, retry_attempt=retry_attempt)

    def save_evidence(self, task_id, evidence):
        """Keep the same evidence for every researcher and reviewer on this task."""
        task_id = _task_id(task_id)
        encoded = _json(evidence)
        with self._write() as db:
            _ensure_tables(db)
            db.execute("INSERT INTO model_task_evidence VALUES (?, ?) ON CONFLICT(task_id) DO NOTHING",
                       (task_id, encoded))
            saved, = db.execute("SELECT evidence FROM model_task_evidence WHERE task_id = ?", (task_id,)).fetchone()
            if saved != encoded:
                raise ValueError("A different evidence snapshot is recorded for this task")

    def original_evidence(self, task_id):
        task_id = _task_id(task_id)
        with self._write() as db:
            _ensure_tables(db)
            snapshot = db.execute("SELECT evidence FROM model_task_evidence WHERE task_id = ?", (task_id,)).fetchone()
            if snapshot is not None:
                return json.loads(snapshot[0])
            # Databases from before task snapshots still contain the researcher's complete input.
            row = db.execute("SELECT request FROM model_revision_calls WHERE task_id = ? ORDER BY revision LIMIT 1",
                             (task_id,)).fetchone()
        if row is not None:
            messages = json.loads(row[0])["body"]["messages"]
            payload = next(message["content"] for message in messages if message["role"] == "user")
            return json.loads(payload)["table"]
        raise MissingOriginalEvidence("Cannot resume: the database contains no original evidence for this task")

    def begin_in(self, db, task_id, revision, request, *, retry_attempt=None):
        """Enroll in the caller's write transaction. Dispatch only after its commit."""
        if not db.in_transaction:
            raise ValueError("begin_in requires an active SQLite write transaction")
        key = _key(task_id, revision)
        if not isinstance(request, dict):
            raise ValueError("The request descriptor must be a JSON object")
        encoded = _json(request)
        _ensure_tables(db)
        row = db.execute("SELECT request, attempt, answer FROM model_revision_calls "
                         "WHERE task_id = ? AND revision = ?", key).fetchone()
        if row is None:
            if retry_attempt is not None:
                raise ValueError("No model call exists for this retry attempt")
        else:
            saved_request, attempt, answer = row
            if saved_request != encoded:
                raise ValueError("A different request is recorded for this revision")
            if answer is not None:
                return None, json.loads(answer)
            if retry_attempt != attempt:
                raise UncertainModelCall(task_id, revision, attempt)

        attempt = secrets.token_hex(16)
        db.execute("""INSERT INTO model_revision_calls(task_id, revision, request, attempt)
                      VALUES (?, ?, ?, ?) ON CONFLICT(task_id, revision)
                      DO UPDATE SET attempt = excluded.attempt""", (*key, encoded, attempt))
        return attempt, None

    def complete(self, task_id, revision, attempt, answer):
        """Record a result for the current attempt, including an identical retry."""
        key = _key(task_id, revision)
        if not isinstance(answer, dict):
            raise ValueError("The model answer must be a JSON object")
        encoded = _json(answer)
        with self._write() as db:
            _ensure_tables(db)
            row = db.execute("SELECT attempt, answer FROM model_revision_calls "
                             "WHERE task_id = ? AND revision = ?", key).fetchone()
            if row is None or row[0] != attempt:
                raise ValueError("No matching current model call attempt for this revision")
            if row[1] is None:
                db.execute("UPDATE model_revision_calls SET answer = ? WHERE task_id = ? AND revision = ?",
                           (encoded, *key))
            elif row[1] != encoded:
                raise ValueError("A different answer is already recorded for this attempt")
