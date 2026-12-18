"""A posted claim and its receipt lines commit in the same transaction."""

from psycopg.types.json import Jsonb


def create_tables(db):
    db.execute("""
        CREATE TABLE claims (
            id text PRIMARY KEY,
            items jsonb NOT NULL,
            state text NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'posted', 'withdrawn'))
        );
        CREATE TABLE booked (
            ticket text PRIMARY KEY,
            claim text NOT NULL REFERENCES claims(id),
            cents integer NOT NULL CHECK (cents >= 0)
        )
    """)


def manifest(key, items):
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Missing claim ID")
    if (
        not isinstance(items, dict)
        or not items
        or any(
            not isinstance(ticket, str)
            or not ticket.strip()
            or type(cents) is not int
            or not 0 <= cents <= 2_147_483_647
            for ticket, cents in items.items()
        )
    ):
        raise ValueError("Expected a nonempty map of receipt IDs to integer cents")
    return Jsonb(items.copy())


def register(db, key, items):
    db.execute(
        "INSERT INTO claims(id, items) VALUES (%s, %s)", (key, manifest(key, items))
    )


def decide(db, key, items, action):
    """Return the durable decision, or a provisional one inside a caller transaction."""
    if action not in ("posted", "withdrawn"):
        raise ValueError("Unknown action")
    snapshot = manifest(key, items)
    with db.transaction():
        won = db.execute(
            """UPDATE claims SET state=%s
               WHERE id=%s AND items=%s AND state='pending' RETURNING state""",
            (action, key, snapshot),
        ).fetchone()
        if won:
            if action == "posted":
                db.execute(
                    """INSERT INTO booked(ticket, claim, cents)
                       SELECT key, id, value::integer
                       FROM claims, jsonb_each_text(items) WHERE id=%s ORDER BY key""",
                    (key,),
                )
            return won[0]
        # A new READ COMMITTED statement sees the winner after a lock wait.
        row = db.execute(
            "SELECT state, items=%s FROM claims WHERE id=%s", (snapshot, key)
        ).fetchone()
        if row is None:
            return "missing"
        return row[0] if row[1] else "conflict"


def receipt(db, key):
    """Read the decision and its actual line items from one statement snapshot."""
    return db.execute(
        """SELECT state, coalesce(jsonb_object_agg(ticket, cents)
                   FILTER (WHERE ticket IS NOT NULL), '{}'::jsonb)
           FROM claims LEFT JOIN booked ON id=claim WHERE id=%s GROUP BY id""",
        (key,),
    ).fetchone()
