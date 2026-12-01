"""Transactional first-writer ownership binding and runtime key storage."""
from src.database.session_owners import ownership_connection


def get_secret(path, candidate):
    with ownership_connection(path) as db:
        db.execute("INSERT OR IGNORE INTO settings VALUES ('secret', ?)", (candidate,))
        return db.execute("SELECT value FROM settings WHERE name='secret'").fetchone()[0]


def bind_owner(path, session, candidates, new_owner, history_path):
    with ownership_connection(path) as db:
        row = db.execute("SELECT owner FROM owners WHERE session=?", (session,)).fetchone()
        if row:
            return row[0] if row[0] in candidates else None
        if history_path.exists():
            return None
        db.execute("INSERT INTO owners VALUES (?, ?)", (session, new_owner))
        return new_owner
