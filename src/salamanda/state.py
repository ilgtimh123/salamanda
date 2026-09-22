from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time


@dataclass(frozen=True)
class TaskRow:
    repo_id: str
    task_id: str
    spec_hash: str
    status: str
    attempts: int
    next_retry_at: float
    branch: str | None
    last_error: str | None


class StateDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init()

    def _init(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS repo_state (
                    repo_id TEXT PRIMARY KEY,
                    last_remote_sha TEXT,
                    last_scan_at REAL,
                    last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS task_state (
                    repo_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    spec_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    branch TEXT,
                    last_error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (repo_id, task_id)
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def recover_running(self) -> int:
        """Move tasks left in running state by a crashed/restarted controller back to retry."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='retry', next_retry_at=0,
                    last_error=CASE
                        WHEN last_error IS NULL OR last_error='' THEN 'controller restarted while task was running'
                        ELSE last_error || '\ncontroller restarted while task was running'
                    END,
                    updated_at=?
                WHERE status='running'
                """,
                (time.time(),),
            )
            return int(cur.rowcount)

    def update_repo(self, repo_id: str, sha: str | None, error: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO repo_state(repo_id,last_remote_sha,last_scan_at,last_error)
                VALUES(?,?,?,?)
                ON CONFLICT(repo_id) DO UPDATE SET
                    last_remote_sha=excluded.last_remote_sha,
                    last_scan_at=excluded.last_scan_at,
                    last_error=excluded.last_error
                """,
                (repo_id, sha, time.time(), error),
            )

    def upsert_discovered(self, repo_id: str, task_id: str, spec_hash: str, branch: str) -> TaskRow:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM task_state WHERE repo_id=? AND task_id=?", (repo_id, task_id)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO task_state(repo_id,task_id,spec_hash,status,attempts,next_retry_at,branch,last_error,updated_at)
                    VALUES(?,?,?,'pending',0,0,?,NULL,?)
                    """,
                    (repo_id, task_id, spec_hash, branch, now),
                )
            elif row["spec_hash"] != spec_hash and row["status"] != "running":
                self._conn.execute(
                    """
                    UPDATE task_state SET spec_hash=?,status='pending',attempts=0,next_retry_at=0,
                        branch=?,last_error=NULL,updated_at=?
                    WHERE repo_id=? AND task_id=?
                    """,
                    (spec_hash, branch, now, repo_id, task_id),
                )
            return self.get_task(repo_id, task_id)

    def get_task(self, repo_id: str, task_id: str) -> TaskRow:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_state WHERE repo_id=? AND task_id=?", (repo_id, task_id)
            ).fetchone()
            if row is None:
                raise KeyError((repo_id, task_id))
            return TaskRow(**{k: row[k] for k in TaskRow.__dataclass_fields__})

    def list_ready(self, max_attempts: int) -> list[TaskRow]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT repo_id,task_id,spec_hash,status,attempts,next_retry_at,branch,last_error
                FROM task_state
                WHERE status IN ('pending','retry') AND attempts < ? AND next_retry_at <= ?
                ORDER BY updated_at ASC
                """,
                (max_attempts, now),
            ).fetchall()
            return [TaskRow(**dict(r)) for r in rows]

    def mark_running(self, repo_id: str, task_id: str) -> int:
        with self._lock, self._conn:
            row = self.get_task(repo_id, task_id)
            attempts = row.attempts + 1
            self._conn.execute(
                "UPDATE task_state SET status='running',attempts=?,updated_at=? WHERE repo_id=? AND task_id=?",
                (attempts, time.time(), repo_id, task_id),
            )
            return attempts

    def mark_completed(self, repo_id: str, task_id: str, branch: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE task_state SET status='completed',branch=?,last_error=NULL,next_retry_at=0,updated_at=?
                   WHERE repo_id=? AND task_id=?""",
                (branch, time.time(), repo_id, task_id),
            )

    def mark_failed(self, repo_id: str, task_id: str, error: str, retry_after: int | None) -> None:
        status = "retry" if retry_after is not None else "failed"
        next_retry = time.time() + retry_after if retry_after is not None else 0
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE task_state SET status=?,last_error=?,next_retry_at=?,updated_at=?
                   WHERE repo_id=? AND task_id=?""",
                (status, error[-20000:], next_retry, time.time(), repo_id, task_id),
            )

    def snapshot(self) -> dict:
        with self._lock:
            repos = [dict(r) for r in self._conn.execute("SELECT * FROM repo_state ORDER BY repo_id")]
            tasks = [dict(r) for r in self._conn.execute("SELECT * FROM task_state ORDER BY updated_at DESC")]
            return {"repos": repos, "tasks": tasks}
