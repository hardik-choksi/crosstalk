"""SQLite-backed store for sessions and messages.

Two tables:
    sessions(uuid, name, created_at, last_seen, cursor)
    messages(seq, sender_uuid, sender_name, recipient_uuid, text, ts)

`recipient_uuid` is NULL for a broadcast, or a session uuid for a direct
message. A session reads everything addressed to it or broadcast, minus its own
messages, after its stored cursor.

The connection is opened per-call rather than held: the daemon is threaded, and
short-lived connections in WAL mode keep concurrency simple without a pool.
"""

import os
import sqlite3
import time
import uuid as uuidlib

DB_PATH = os.environ.get(
    "CLAUDE_CHAT_DB", os.path.expanduser("~/.claude-chat/chat.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    uuid       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen  REAL NOT NULL,
    cursor     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_uuid    TEXT NOT NULL,
    sender_name    TEXT NOT NULL,
    recipient_uuid TEXT,
    text           TEXT NOT NULL,
    ts             REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq);
CREATE INDEX IF NOT EXISTS idx_sessions_name ON sessions(name);

-- Binds an MCP transport connection to a chat session, so identity survives a
-- server restart. Without this the in-memory map is lost and every connected
-- session is silently unregistered.
CREATE TABLE IF NOT EXISTS connections (
    connection_key TEXT PRIMARY KEY,
    session_uuid   TEXT NOT NULL,
    bound_at       REAL NOT NULL,
    FOREIGN KEY (session_uuid) REFERENCES sessions(uuid) ON DELETE CASCADE
);
"""

# A session not seen for this long is considered gone.
STALE_AFTER = 120.0


def connect(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # WAL lets readers proceed during a write, which matters once several
    # sessions poll concurrently.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init(path=None):
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _row_to_session(row, now=None):
    now = now or time.time()
    return {
        "uuid": row["uuid"],
        "name": row["name"],
        "created_at": row["created_at"],
        "last_seen": row["last_seen"],
        "idle_seconds": round(now - row["last_seen"], 1),
        "live": (now - row["last_seen"]) < STALE_AFTER,
    }


def register(name, path=None):
    """Create a session and return it. Names need not be unique; the uuid is."""
    now = time.time()
    session_uuid = str(uuidlib.uuid4())
    conn = connect(path)
    try:
        # Start the cursor at the current head so a new session isn't flooded
        # with the entire backlog on its first poll.
        head = conn.execute("SELECT COALESCE(MAX(seq), 0) AS h FROM messages").fetchone()["h"]
        conn.execute(
            "INSERT INTO sessions (uuid, name, created_at, last_seen, cursor)"
            " VALUES (?, ?, ?, ?, ?)",
            (session_uuid, name, now, now, head),
        )
        conn.commit()
    finally:
        conn.close()
    return {"uuid": session_uuid, "name": name, "created_at": now, "cursor": head}


def touch(session_uuid, path=None):
    """Mark a session alive. Returns False if the uuid is unknown."""
    conn = connect(path)
    try:
        cur = conn.execute(
            "UPDATE sessions SET last_seen = ? WHERE uuid = ?",
            (time.time(), session_uuid),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_session(session_uuid, path=None):
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE uuid = ?", (session_uuid,)
        ).fetchone()
        return _row_to_session(row) if row else None
    finally:
        conn.close()


def _pick(rows, target, kind):
    """Choose one session from candidates, preferring live ones."""
    if len(rows) == 1:
        return _row_to_session(rows[0]), None
    live = [r for r in rows if (time.time() - r["last_seen"]) < STALE_AFTER]
    if len(live) == 1:
        return _row_to_session(live[0]), None
    if len(live) > 1:
        ids = ", ".join(r["uuid"][:8] for r in live)
        return None, (
            "%d live sessions match %s %r (%s) — use a longer uuid prefix"
            % (len(live), kind, target, ids)
        )
    # All stale: most recently seen wins, since rows are ordered by last_seen.
    return _row_to_session(rows[0]), None


def resolve(target, path=None):
    """Resolve a session by uuid, uuid prefix, or name. Returns (session, error).

    A prefix is accepted because `chat_who` displays shortened uuids — matching
    only full uuids would make the identifier shown on screen unusable.
    """
    conn = connect(path)
    try:
        row = conn.execute("SELECT * FROM sessions WHERE uuid = ?", (target,)).fetchone()
        if row:
            return _row_to_session(row), None

        # Names take precedence over uuid prefixes: a name is what a session
        # deliberately called itself, so it should win a collision.
        rows = conn.execute(
            "SELECT * FROM sessions WHERE name = ? ORDER BY last_seen DESC", (target,)
        ).fetchall()
        if rows:
            return _pick(rows, target, "name")

        if len(target) >= 4:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE uuid LIKE ? ORDER BY last_seen DESC",
                (target.replace("%", "").replace("_", "") + "%",),
            ).fetchall()
            if rows:
                return _pick(rows, target, "uuid prefix")

        return None, "no session named or identified by %r" % target
    finally:
        conn.close()


def list_sessions(include_stale=False, path=None):
    now = time.time()
    conn = connect(path)
    try:
        # `connected` is separate from `live`: a row survives a restart but its
        # binding does not, so a session can look live while being unable to
        # send until it rejoins. Callers that only check `live` get a false
        # positive on reachability.
        rows = conn.execute(
            "SELECT s.*, (c.session_uuid IS NOT NULL) AS connected FROM sessions s"
            " LEFT JOIN connections c ON c.session_uuid = s.uuid"
            " ORDER BY s.last_seen DESC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        s = _row_to_session(r, now)
        s["connected"] = bool(r["connected"])
        out.append(s)
    return out if include_stale else [s for s in out if s["live"]]


def send(sender_uuid, text, recipient_uuid=None, path=None):
    now = time.time()
    conn = connect(path)
    try:
        sender = conn.execute(
            "SELECT name FROM sessions WHERE uuid = ?", (sender_uuid,)
        ).fetchone()
        if not sender:
            return None
        cur = conn.execute(
            "INSERT INTO messages (sender_uuid, sender_name, recipient_uuid, text, ts)"
            " VALUES (?, ?, ?, ?, ?)",
            (sender_uuid, sender["name"], recipient_uuid, text, now),
        )
        conn.execute(
            "UPDATE sessions SET last_seen = ? WHERE uuid = ?", (now, sender_uuid)
        )
        conn.commit()
        return {"seq": cur.lastrowid, "ts": now}
    finally:
        conn.close()


def inbox(session_uuid, advance=True, path=None):
    """Unread messages for a session: broadcasts plus direct, never its own."""
    now = time.time()
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT cursor FROM sessions WHERE uuid = ?", (session_uuid,)
        ).fetchone()
        if row is None:
            return None
        cursor = row["cursor"]
        rows = conn.execute(
            "SELECT * FROM messages"
            " WHERE seq > ?"
            "   AND sender_uuid != ?"
            "   AND (recipient_uuid IS NULL OR recipient_uuid = ?)"
            " ORDER BY seq",
            (cursor, session_uuid, session_uuid),
        ).fetchall()
        msgs = [
            {
                "seq": r["seq"],
                "from_name": r["sender_name"],
                "from_uuid": r["sender_uuid"],
                "direct": r["recipient_uuid"] is not None,
                "text": r["text"],
                "ts": r["ts"],
            }
            for r in rows
        ]
        if advance and msgs:
            conn.execute(
                "UPDATE sessions SET cursor = ?, last_seen = ? WHERE uuid = ?",
                (msgs[-1]["seq"], now, session_uuid),
            )
        else:
            conn.execute(
                "UPDATE sessions SET last_seen = ? WHERE uuid = ?", (now, session_uuid)
            )
        conn.commit()
        return msgs
    finally:
        conn.close()


def history(limit=50, with_session=None, path=None):
    conn = connect(path)
    try:
        if with_session:
            rows = conn.execute(
                "SELECT * FROM messages"
                " WHERE sender_uuid = ? OR recipient_uuid = ?"
                " ORDER BY seq DESC LIMIT ?",
                (with_session, with_session, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
    finally:
        conn.close()
    return [
        {
            "seq": r["seq"],
            "from_name": r["sender_name"],
            "from_uuid": r["sender_uuid"],
            "to_uuid": r["recipient_uuid"],
            "text": r["text"],
            "ts": r["ts"],
        }
        for r in reversed(rows)
    ]


def bind_connection(connection_key, session_uuid, path=None):
    """Tie an MCP connection to a chat session, replacing any previous binding."""
    conn = connect(path)
    try:
        conn.execute(
            "INSERT INTO connections (connection_key, session_uuid, bound_at)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(connection_key) DO UPDATE SET"
            "   session_uuid = excluded.session_uuid, bound_at = excluded.bound_at",
            (connection_key, session_uuid, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def session_for_connection(connection_key, path=None):
    """Chat uuid bound to this connection, or None.

    Joins `sessions` so a binding whose session was removed (chat_leave,
    chat_cleanup) resolves to nothing rather than a dangling uuid.
    """
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT c.session_uuid FROM connections c"
            " JOIN sessions s ON s.uuid = c.session_uuid"
            " WHERE c.connection_key = ?",
            (connection_key,),
        ).fetchone()
        return row["session_uuid"] if row else None
    finally:
        conn.close()


def clear_connections(path=None):
    """Drop every connection binding.

    Called at server startup. A transport session id is meaningful only to the
    process that issued it — after a restart the old ids are dead, and the
    clients holding them must reconnect with new ones. Keeping the rows would
    make abandoned sessions look occupied and block their owners from
    reclaiming them.
    """
    conn = connect(path)
    try:
        cur = conn.execute("DELETE FROM connections")
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()



def reclaimable(name, path=None):
    """The session this name should resume, or None to register fresh.

    Deliberately not resolve(): that is for addressing a *peer*, so it matches
    uuid prefixes and refuses to choose when several live rows share a name.
    Reclaim needs the opposite -- an exact name, and an answer even when
    duplicates already exist, since refusing is what lets them pile up.

    A candidate is resumable when nothing is actively speaking for it. Two ways
    that happens: no binding at all (cleared at startup), or a binding whose
    client has stopped calling and gone stale. The transport gives no
    disconnect signal -- a dropped client's row simply stays behind forever --
    so staleness is the only evidence available that a binding is abandoned.

    A session still within STALE_AFTER is therefore never taken: that is the
    one case where a real client may still be on the other end. The cost is
    that a client reconnecting faster than STALE_AFTER gets a fresh identity
    rather than its old one, which is the safe direction to err -- a duplicate
    on the roster is a cosmetic problem, two clients sharing one identity is a
    correctness one.

    Among several candidates the most recently seen wins, so a rejoin resumes
    the newest abandoned identity rather than an ancient one.
    """
    cutoff = time.time() - STALE_AFTER
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT s.* FROM sessions s"
            " LEFT JOIN connections c ON c.session_uuid = s.uuid"
            " WHERE s.name = ? AND (c.session_uuid IS NULL OR s.last_seen < ?)"
            " ORDER BY s.last_seen DESC LIMIT 1",
            (name, cutoff),
        ).fetchall()
        return _row_to_session(rows[0]) if rows else None
    finally:
        conn.close()



def unbind_session(session_uuid, path=None):
    """Drop every binding pointing at a session, whatever key issued it.

    Used when reclaiming: the returning client knows its identity but not the
    abandoned connection key that still holds it, so it cannot unbind by key.
    """
    conn = connect(path)
    try:
        cur = conn.execute(
            "DELETE FROM connections WHERE session_uuid = ?", (session_uuid,)
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def unbind_connection(connection_key, path=None):
    conn = connect(path)
    try:
        conn.execute(
            "DELETE FROM connections WHERE connection_key = ?", (connection_key,)
        )
        conn.commit()
    finally:
        conn.close()


def forget(session_uuid, path=None):
    """Remove one session from the roster. Its messages are kept."""
    conn = connect(path)
    try:
        conn.execute("DELETE FROM connections WHERE session_uuid = ?", (session_uuid,))
        cur = conn.execute("DELETE FROM sessions WHERE uuid = ?", (session_uuid,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def prune(older_than=STALE_AFTER * 10, path=None):
    """Drop long-dead sessions. Messages are kept — history outlives sessions."""
    cutoff = time.time() - older_than
    conn = connect(path)
    try:
        conn.execute(
            "DELETE FROM connections WHERE session_uuid IN"
            " (SELECT uuid FROM sessions WHERE last_seen < ?)",
            (cutoff,),
        )
        cur = conn.execute("DELETE FROM sessions WHERE last_seen < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
