import sqlite3
import time
from contextlib import closing
from pathlib import Path

from src.presenter import ViewTrend, view_trend


class ViewHistory:
    """Keep the latest 168 actual observations per Instagram media ID."""

    def __init__(self, path: Path):
        self.path = path

    def observe(self, media_id: str, views: int | None, timestamp: int | None = None) -> ViewTrend:
        now = int(time.time()) if timestamp is None else timestamp
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=0.05)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS observations (
                media_id TEXT, observed INTEGER, views INTEGER, PRIMARY KEY(media_id, observed))""")
            if views is not None:
                db.execute("INSERT OR REPLACE INTO observations VALUES (?, ?, ?)", (media_id, now, views))
                db.execute("""DELETE FROM observations WHERE media_id=? AND observed < (
                    SELECT observed FROM observations WHERE media_id=? ORDER BY observed DESC LIMIT 1 OFFSET 167
                )""", (media_id, media_id))
            rows = db.execute("SELECT observed, views FROM observations WHERE media_id=? ORDER BY observed",
                              (media_id,)).fetchall()
        return view_trend(rows)
