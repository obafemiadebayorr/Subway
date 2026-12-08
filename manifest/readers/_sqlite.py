"""Read-only opens for provider stores another app keeps writing."""
from __future__ import annotations

import os
import sqlite3


def open_ro(db_path) -> sqlite3.Connection:
    """A read-only connection, or an immutable snapshot when that cannot open.

    mode=ro still needs the store's lock and shared-memory files; a sandboxed process or a
    store mid-checkpoint refuses them with "unable to open database file". sqlite connects
    lazily, so the probe query is what surfaces that. The snapshot may lag a write in flight;
    the per-source cursor picks the rest up on the next read."""
    path = os.fspath(db_path)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return con
    except sqlite3.OperationalError:
        con.close()
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
