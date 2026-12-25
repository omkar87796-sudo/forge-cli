"""Persistent sessions in SQLite (~/.config/forge/sessions.db).

Unlike tools where Ctrl+C loses your session, Forge autosaves every turn so
`forge --continue` / `/resume` always brings you back exactly where you were.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path

from .config import forge_home


def db_path() -> Path:
    return forge_home() / "sessions.db"


def _conn() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY, title TEXT, cwd TEXT, created REAL, updated REAL, messages TEXT
        )"""
    )
    return conn


class SessionStore:
    def __init__(self, cwd: str):
        self.cwd = cwd
        self.id = str(uuid.uuid4())[:8]
        self.title = "New session"
        self.messages: list[dict] = []
        self._conn = _conn()

    def new(self, title: str = "New session") -> str:
        self.id = str(uuid.uuid4())[:8]
        self.title = title
        self.messages = []
        self.save()
        return self.id

    def save(self):
        now = time.time()
        self._conn.execute(
            "INSERT INTO sessions(id,title,cwd,created,updated,messages) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, updated=excluded.updated, messages=excluded.messages",
            (self.id, self.title, self.cwd, now, now, json.dumps(self.messages)),
        )
        self._conn.commit()

    def load(self, session_id: str) -> bool:
        row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            return False
        self.id = row["id"]
        self.title = row["title"]
        self.messages = json.loads(row["messages"] or "[]")
        return True

    def latest(self):
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE cwd=? ORDER BY updated DESC LIMIT 1", (self.cwd,)
        ).fetchone()
        if row:
            self.load(row["id"])
        return row

    def list_recent(self, limit: int = 20):
        rows = self._conn.execute(
            "SELECT id,title,cwd,updated FROM sessions ORDER BY updated DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def append(self, role: str, content):
        self.messages.append({"role": role, "content": content})
        self.save()
