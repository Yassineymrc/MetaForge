"""Local processing history (SQLite). Stores outcomes only - never metadata values."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Optional

from app.core.models import ProcessReport
from app.core.settings import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finished TEXT, source TEXT, output TEXT, preset TEXT, status TEXT, strategy TEXT,
    media_verdict TEXT, removed INTEGER, edited INTEGER, preserved INTEGER, problems INTEGER
)"""


class History:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or (data_dir() / "history.sqlite3")
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=10)

    def add(self, r: ProcessReport, store_paths: bool = True) -> None:
        c = r.counts()
        src = r.source if store_paths else Path(r.source).name
        out = r.output if store_paths else (Path(r.output).name if r.output else "")
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO history (finished, source, output, preset, status, strategy, media_verdict, removed, "
                "edited, preserved, problems) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (r.finished, src, out, r.preset, r.status, r.strategy, r.media_verdict, c.get("removed", 0),
                 c.get("edited", 0) + c.get("added", 0), c.get("preserved", 0) + c.get("protected", 0),
                 c.get("failed", 0) + c.get("unexpected", 0) + len(r.errors)))

    def rows(self, limit: int = 1_000_000) -> list[dict]:
        with self._lock, self._conn() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,))]

    def clear(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM history")
        with self._lock:
            conn = self._conn()
            conn.isolation_level = None
            conn.execute("VACUUM")
            conn.close()
