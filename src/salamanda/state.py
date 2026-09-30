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
    source_sha: str | None
    source_path: str | None
    status: str
    priority: int
    attempts: int
    next_retry_at: float
    branch: str | None
    last_error: str | None
    rejection_stage: str | None
    rejection_error_class: str | None
    rejected_at: float | None
    retriable: int


@dataclass(frozen=True)
class StepRow:
    repo_id: str
    task_id: str
    step_id: str
    status: str
    attempts: int
    unit_name: str | None
    exit_code: int | None
    last_error: str | None
    started_at: float | None
    finished_at: float | None
    health_status: str | None
    heartbeat_at: float | None
    progress_json: str | None
    health_updated_at: float | None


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
                    source_sha TEXT,
                    source_path TEXT,
                    status TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 50,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    branch TEXT,
                    last_error TEXT,
                    rejection_stage TEXT,
                    rejection_error_class TEXT,
                    rejected_at REAL,
                    retriable INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (repo_id, task_id)
                );
                CREATE TABLE IF NOT EXISTS step_state (
                    repo_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    unit_name TEXT,
                    exit_code INTEGER,
                    last_error TEXT,
                    started_at REAL,
                    finished_at REAL,
                    health_status TEXT,
                    heartbeat_at REAL,
                    progress_json TEXT,
                    health_updated_at REAL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (repo_id, task_id, step_id)
                );
                CREATE INDEX IF NOT EXISTS idx_step_task
                    ON step_state(repo_id, task_id, status);
                CREATE TABLE IF NOT EXISTS control_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_lifecycle (
                    repo_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    lifecycle_stage TEXT NOT NULL,
                    lifecycle_detail TEXT,
                    lifecycle_updated_at REAL NOT NULL,
                    status_publication_status TEXT,
                    status_publication_error_class TEXT,
                    status_publication_error TEXT,
                    status_publication_failed_at REAL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (repo_id, task_id)
                );
                """
            )
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(task_state)")
            }
            if "priority" not in columns:
                self._conn.execute(
                    "ALTER TABLE task_state ADD COLUMN priority INTEGER NOT NULL DEFAULT 50"
                )
            for name, sql_type in (
                ("source_sha", "TEXT"),
                ("source_path", "TEXT"),
                ("rejection_stage", "TEXT"),
                ("rejection_error_class", "TEXT"),
                ("rejected_at", "REAL"),
                ("retriable", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if name not in columns:
                    self._conn.execute(
                        f"ALTER TABLE task_state ADD COLUMN {name} {sql_type}"
                    )
            step_columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(step_state)")
            }
            for name, sql_type in (
                ("health_status", "TEXT"),
                ("heartbeat_at", "REAL"),
                ("progress_json", "TEXT"),
                ("health_updated_at", "REAL"),
            ):
                if name not in step_columns:
                    self._conn.execute(
                        f"ALTER TABLE step_state ADD COLUMN {name} {sql_type}"
                    )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def recover_legacy_running(self) -> int:
        """Requeue only legacy tasks.

        Step-mode tasks keep status=running so a re-attachable executor can
        reconcile the persisted step handle after controller restart.
        """
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='retry', next_retry_at=0,
                    last_error=CASE
                        WHEN last_error IS NULL OR last_error='' THEN 'controller restarted while legacy task was running'
                        ELSE last_error || '\ncontroller restarted while legacy task was running'
                    END,
                    updated_at=?
                WHERE status='running'
                  AND NOT EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=task_state.repo_id
                        AND s.task_id=task_state.task_id
                  )
                """,
                (time.time(),),
            )
            return int(cur.rowcount)

    def recover_running(self) -> int:
        """Backward-compatible alias used by older callers."""
        return self.recover_legacy_running()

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

    def upsert_discovered(
        self,
        repo_id: str,
        task_id: str,
        spec_hash: str,
        branch: str,
        priority: int = 50,
        source_sha: str | None = None,
        source_path: str | None = None,
    ) -> TaskRow:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM task_state WHERE repo_id=? AND task_id=?", (repo_id, task_id)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO task_state(
                        repo_id,task_id,spec_hash,source_sha,source_path,status,priority,attempts,
                        next_retry_at,branch,last_error,rejection_stage,rejection_error_class,
                        rejected_at,retriable,updated_at
                    )
                    VALUES(?,?,?,?,?,'pending',?,0,0,?,NULL,NULL,NULL,NULL,1,?)
                    """,
                    (
                        repo_id,
                        task_id,
                        spec_hash,
                        source_sha,
                        source_path,
                        int(priority),
                        branch,
                        now,
                    ),
                )
            elif row["status"] == "discovery_rejected":
                self._conn.execute(
                    """
                    UPDATE task_state
                    SET spec_hash=?,source_sha=?,source_path=?,status='pending',
                        priority=?,attempts=0,next_retry_at=0,branch=?,last_error=NULL,
                        rejection_stage=NULL,rejection_error_class=NULL,rejected_at=NULL,
                        retriable=1,updated_at=?
                    WHERE repo_id=? AND task_id=?
                    """,
                    (
                        spec_hash,
                        source_sha,
                        source_path,
                        int(priority),
                        branch,
                        now,
                        repo_id,
                        task_id,
                    ),
                )
            elif row["spec_hash"] != spec_hash:
                conflict = (
                    "immutable task identity violation: task ID was "
                    f"already registered with hash {row['spec_hash']}; "
                    f"new hash is {spec_hash}. Create a new task ID."
                )
                if row["status"] in {"pending", "retry"}:
                    self._conn.execute(
                        """
                        UPDATE task_state
                        SET status='spec_conflict',
                            last_error=?,
                            next_retry_at=0,
                            updated_at=?
                        WHERE repo_id=? AND task_id=?
                        """,
                        (conflict, now, repo_id, task_id),
                    )
                elif row["status"] in {"running", "publish_pending"}:
                    self._conn.execute(
                        """
                        UPDATE task_state
                        SET last_error=?,updated_at=?
                        WHERE repo_id=? AND task_id=?
                        """,
                        (conflict, now, repo_id, task_id),
                    )
                elif row["status"] == "completed":
                    completed_conflict = (
                        conflict
                        + " The previously completed execution remains immutable; "
                        "the current repository task definition is rejected as a "
                        "post-completion identity mismatch."
                    )
                    self._conn.execute(
                        """
                        UPDATE task_state
                        SET last_error=?,
                            rejection_stage='immutable_identity',
                            rejection_error_class='SpecHashMismatch',
                            rejected_at=?,
                            retriable=0,
                            updated_at=?
                        WHERE repo_id=? AND task_id=?
                        """,
                        (completed_conflict, now, now, repo_id, task_id),
                    )
            elif row["spec_hash"] == spec_hash and row["source_sha"] is None and source_sha:
                self._conn.execute(
                    """
                    UPDATE task_state
                    SET source_sha=?,source_path=COALESCE(source_path,?),updated_at=?
                    WHERE repo_id=? AND task_id=?
                    """,
                    (source_sha, source_path, now, repo_id, task_id),
                )
            return self.get_task(repo_id, task_id)

    def mark_discovery_rejected(
        self,
        repo_id: str,
        task_id: str,
        spec_hash: str,
        *,
        source_sha: str | None,
        source_path: str | None,
        branch: str | None,
        priority: int = 50,
        stage: str = "discovery",
        error_class: str,
        error_message: str,
        retriable: bool = False,
    ) -> TaskRow:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO task_state(
                    repo_id,task_id,spec_hash,source_sha,source_path,status,priority,
                    attempts,next_retry_at,branch,last_error,rejection_stage,
                    rejection_error_class,rejected_at,retriable,updated_at
                )
                VALUES(?,?,?,?,?,'discovery_rejected',?,0,0,?,?,?,?,?,?,?)
                ON CONFLICT(repo_id,task_id) DO UPDATE SET
                    spec_hash=excluded.spec_hash,
                    source_sha=excluded.source_sha,
                    source_path=excluded.source_path,
                    status='discovery_rejected',
                    priority=excluded.priority,
                    attempts=0,
                    next_retry_at=0,
                    branch=excluded.branch,
                    last_error=excluded.last_error,
                    rejection_stage=excluded.rejection_stage,
                    rejection_error_class=excluded.rejection_error_class,
                    rejected_at=excluded.rejected_at,
                    retriable=excluded.retriable,
                    updated_at=excluded.updated_at
                WHERE task_state.status NOT IN ('running','publish_pending','completed')
                """,
                (
                    repo_id,
                    task_id,
                    spec_hash,
                    source_sha,
                    source_path,
                    int(priority),
                    branch,
                    error_message[-20000:],
                    stage,
                    error_class,
                    now,
                    1 if retriable else 0,
                    now,
                ),
            )
            self._mark_lifecycle_unlocked(
                repo_id,
                task_id,
                "DISCOVERY_REJECTED",
                error_message,
                now,
            )
            return self.get_task(repo_id, task_id)

    def mark_lifecycle(
        self,
        repo_id: str,
        task_id: str,
        stage: str,
        detail: str | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._mark_lifecycle_unlocked(repo_id, task_id, stage, detail, time.time())

    def _mark_lifecycle_unlocked(
        self,
        repo_id: str,
        task_id: str,
        stage: str,
        detail: str | None,
        now: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO task_lifecycle(
                repo_id,task_id,lifecycle_stage,lifecycle_detail,
                lifecycle_updated_at,status_publication_status,
                status_publication_error_class,status_publication_error,
                status_publication_failed_at,updated_at
            )
            VALUES(?,?,?,?,?,NULL,NULL,NULL,NULL,?)
            ON CONFLICT(repo_id,task_id) DO UPDATE SET
                lifecycle_stage=excluded.lifecycle_stage,
                lifecycle_detail=excluded.lifecycle_detail,
                lifecycle_updated_at=excluded.lifecycle_updated_at,
                updated_at=excluded.updated_at
            """,
            (
                repo_id,
                task_id,
                stage,
                detail[-20000:] if detail else None,
                now,
                now,
            ),
        )

    def _mark_status_publication_failed_unlocked(
        self,
        repo_id: str,
        task_id: str,
        error_class: str,
        error_message: str,
        now: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO task_lifecycle(
                repo_id,task_id,lifecycle_stage,lifecycle_detail,
                lifecycle_updated_at,status_publication_status,
                status_publication_error_class,status_publication_error,
                status_publication_failed_at,updated_at
            )
            VALUES(?,?,'STATUS_PUBLICATION_FAILED',NULL,?,'failed',?,?,?,?)
            ON CONFLICT(repo_id,task_id) DO UPDATE SET
                status_publication_status='failed',
                status_publication_error_class=excluded.status_publication_error_class,
                status_publication_error=excluded.status_publication_error,
                status_publication_failed_at=excluded.status_publication_failed_at,
                updated_at=excluded.updated_at
            """,
            (
                repo_id,
                task_id,
                now,
                error_class,
                error_message[-20000:],
                now,
                now,
            ),
        )

    def _clear_status_publication_error_unlocked(
        self,
        repo_id: str,
        task_id: str,
        now: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO task_lifecycle(
                repo_id,task_id,lifecycle_stage,lifecycle_detail,
                lifecycle_updated_at,status_publication_status,
                status_publication_error_class,status_publication_error,
                status_publication_failed_at,updated_at
            )
            VALUES(?,?,'STATUS_PUBLISHED',NULL,?,'ok',NULL,NULL,NULL,?)
            ON CONFLICT(repo_id,task_id) DO UPDATE SET
                status_publication_status='ok',
                status_publication_error_class=NULL,
                status_publication_error=NULL,
                status_publication_failed_at=NULL,
                updated_at=excluded.updated_at
            """,
            (repo_id, task_id, now, now),
        )

    def mark_status_publication_failed(
        self,
        repo_id: str,
        task_id: str,
        error_class: str,
        error_message: str,
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._mark_status_publication_failed_unlocked(
                repo_id, task_id, error_class, error_message, now
            )

    def clear_status_publication_error(self, repo_id: str, task_id: str) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._clear_status_publication_error_unlocked(repo_id, task_id, now)

    def get_lifecycle(self, repo_id: str, task_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT *
                FROM task_lifecycle
                WHERE repo_id=? AND task_id=?
                """,
                (repo_id, task_id),
            ).fetchone()
            return None if row is None else dict(row)

    def sync_steps(self, repo_id: str, task_id: str, step_ids: tuple[str, ...]) -> None:
        now = time.time()
        with self._lock, self._conn:
            if not step_ids:
                return
            for step_id in step_ids:
                self._conn.execute(
                    """
                    INSERT INTO step_state(
                        repo_id,task_id,step_id,status,attempts,unit_name,exit_code,
                        last_error,started_at,finished_at,updated_at
                    )
                    VALUES(?,?,?,'pending',0,NULL,NULL,NULL,NULL,NULL,?)
                    ON CONFLICT(repo_id,task_id,step_id) DO NOTHING
                    """,
                    (repo_id, task_id, step_id, now),
                )

    def get_task(self, repo_id: str, task_id: str) -> TaskRow:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_state WHERE repo_id=? AND task_id=?", (repo_id, task_id)
            ).fetchone()
            if row is None:
                raise KeyError((repo_id, task_id))
            return TaskRow(**{k: row[k] for k in TaskRow.__dataclass_fields__})

    def get_step(self, repo_id: str, task_id: str, step_id: str) -> StepRow:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,
                       last_error,started_at,finished_at,health_status,heartbeat_at,
                       progress_json,health_updated_at
                FROM step_state
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (repo_id, task_id, step_id),
            ).fetchone()
            if row is None:
                raise KeyError((repo_id, task_id, step_id))
            return StepRow(**dict(row))

    def list_steps(self, repo_id: str, task_id: str) -> list[StepRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,
                       last_error,started_at,finished_at,health_status,heartbeat_at,
                       progress_json,health_updated_at
                FROM step_state
                WHERE repo_id=? AND task_id=?
                ORDER BY rowid
                """,
                (repo_id, task_id),
            ).fetchall()
            return [StepRow(**dict(row)) for row in rows]

    def list_ready(self, max_attempts: int) -> list[TaskRow]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT repo_id,task_id,spec_hash,source_sha,source_path,status,priority,attempts,
                       next_retry_at,branch,last_error,rejection_stage,rejection_error_class,
                       rejected_at,retriable
                FROM task_state
                WHERE status IN ('pending','retry') AND attempts < ? AND next_retry_at <= ?
                ORDER BY priority DESC, updated_at ASC
                """,
                (max_attempts, now),
            ).fetchall()
            return [TaskRow(**dict(r)) for r in rows]

    def list_running_plans(self) -> list[TaskRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.repo_id,t.task_id,t.spec_hash,t.source_sha,t.source_path,t.status,t.priority,t.attempts,
                       t.next_retry_at,t.branch,t.last_error,t.rejection_stage,t.rejection_error_class,
                       t.rejected_at,t.retriable
                FROM task_state t
                WHERE t.status='running'
                  AND EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=t.repo_id AND s.task_id=t.task_id
                  )
                ORDER BY t.priority DESC, t.updated_at ASC
                """
            ).fetchall()
            return [TaskRow(**dict(r)) for r in rows]

    def list_plan_snapshots_needed(self) -> list[TaskRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.repo_id,t.task_id,t.spec_hash,t.source_sha,t.source_path,t.status,t.priority,t.attempts,
                       t.next_retry_at,t.branch,t.last_error,t.rejection_stage,t.rejection_error_class,
                       t.rejected_at,t.retriable
                FROM task_state t
                WHERE t.status IN ('running','publish_pending')
                  AND EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=t.repo_id AND s.task_id=t.task_id
                  )
                ORDER BY t.priority DESC, t.updated_at ASC
                """
            ).fetchall()
            return [TaskRow(**dict(r)) for r in rows]

    def list_recoverable_plans(self) -> list[TaskRow]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.repo_id,t.task_id,t.spec_hash,t.source_sha,t.source_path,t.status,t.priority,t.attempts,
                       t.next_retry_at,t.branch,t.last_error,t.rejection_stage,t.rejection_error_class,
                       t.rejected_at,t.retriable
                FROM task_state t
                WHERE t.status IN ('running','publish_pending')
                  AND t.next_retry_at <= ?
                  AND EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=t.repo_id AND s.task_id=t.task_id
                  )
                ORDER BY
                    CASE WHEN t.status='running' THEN 0 ELSE 1 END,
                    t.priority DESC,
                    t.updated_at ASC
                """,
                (now,),
            ).fetchall()
            return [TaskRow(**dict(r)) for r in rows]

    def claim_task(
        self,
        repo_id: str,
        task_id: str,
        max_attempts: int,
    ) -> int | None:
        """Atomically claim pending/retry work before it enters the thread pool."""
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT status,attempts
                FROM task_state
                WHERE repo_id=? AND task_id=?
                """,
                (repo_id, task_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] not in {"pending", "retry"}:
                return None
            attempts = int(row["attempts"])
            if attempts >= max_attempts:
                return None
            next_attempt = attempts + 1
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='running',attempts=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND status=?
                """,
                (
                    next_attempt,
                    time.time(),
                    repo_id,
                    task_id,
                    row["status"],
                ),
            )
            if cur.rowcount != 1:
                return None
            self._mark_lifecycle_unlocked(repo_id, task_id, "QUEUED", None, time.time())
            return next_attempt

    def has_running_step(self, repo_id: str, task_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM step_state
                WHERE repo_id=? AND task_id=? AND status='running'
                LIMIT 1
                """,
                (repo_id, task_id),
            ).fetchone()
            return row is not None

    def mark_running(self, repo_id: str, task_id: str) -> int:
        with self._lock, self._conn:
            row = self.get_task(repo_id, task_id)
            attempts = row.attempts + 1
            self._conn.execute(
                "UPDATE task_state SET status='running',attempts=?,updated_at=? WHERE repo_id=? AND task_id=?",
                (attempts, time.time(), repo_id, task_id),
            )
            return attempts

    def defer_running_plan(
        self,
        repo_id: str,
        task_id: str,
        retry_after: int,
        reason: str,
    ) -> None:
        """Keep a step plan running but make it ineligible until a future time."""
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE task_state
                SET status='running',next_retry_at=?,last_error=?,updated_at=?
                WHERE repo_id=? AND task_id=?
                """,
                (
                    now + max(0, int(retry_after)),
                    reason[-20000:],
                    now,
                    repo_id,
                    task_id,
                ),
            )
            self._mark_lifecycle_unlocked(repo_id, task_id, "RESOURCE_WAIT", reason, now)

    def mark_completed(self, repo_id: str, task_id: str, branch: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE task_state SET status='completed',branch=?,last_error=NULL,next_retry_at=0,updated_at=?
                   WHERE repo_id=? AND task_id=?""",
                (branch, time.time(), repo_id, task_id),
            )
            self._mark_lifecycle_unlocked(repo_id, task_id, "COMPLETED", branch, time.time())

    def mark_failed(self, repo_id: str, task_id: str, error: str, retry_after: int | None) -> None:
        status = "retry" if retry_after is not None else "failed"
        next_retry = time.time() + retry_after if retry_after is not None else 0
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE task_state SET status=?,last_error=?,next_retry_at=?,updated_at=?
                   WHERE repo_id=? AND task_id=?""",
                (status, error[-20000:], next_retry, time.time(), repo_id, task_id),
            )
            self._mark_lifecycle_unlocked(
                repo_id,
                task_id,
                "EXECUTION_FAILED" if status == "failed" else "RETRY_WAIT",
                error,
                time.time(),
            )

    def mark_publish_pending(
        self,
        repo_id: str,
        task_id: str,
        error: str | None = None,
        retry_after: int = 0,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE task_state
                SET status='publish_pending',last_error=?,next_retry_at=?,updated_at=?
                WHERE repo_id=? AND task_id=?
                """,
                (
                    (error or "")[-20000:] or None,
                    time.time() + max(0, int(retry_after)),
                    time.time(),
                    repo_id,
                    task_id,
                ),
            )
            self._mark_lifecycle_unlocked(repo_id, task_id, "PUBLISH_PENDING", error, time.time())

    def mark_needs_gpt(self, repo_id: str, task_id: str, error: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE task_state
                SET status='needs_gpt',last_error=?,next_retry_at=0,updated_at=?
                WHERE repo_id=? AND task_id=?
                """,
                (error[-20000:], time.time(), repo_id, task_id),
            )
            self._mark_lifecycle_unlocked(repo_id, task_id, "EXECUTION_FAILED", error, time.time())

    def mark_step_running(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        unit_name: str | None = None,
    ) -> int:
        with self._lock, self._conn:
            row = self.get_step(repo_id, task_id, step_id)
            attempts = row.attempts + 1
            now = time.time()
            self._conn.execute(
                """
                UPDATE step_state
                SET status='running',attempts=?,unit_name=?,exit_code=NULL,last_error=NULL,
                    started_at=?,finished_at=NULL,health_status=NULL,heartbeat_at=NULL,
                    progress_json=NULL,health_updated_at=NULL,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (attempts, unit_name, now, now, repo_id, task_id, step_id),
            )
            self._mark_lifecycle_unlocked(repo_id, task_id, "RUNNING", f"step={step_id}", now)
            return attempts

    def mark_step_pending(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        error: str | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE step_state
                SET status='pending',unit_name=NULL,exit_code=NULL,last_error=?,
                    started_at=NULL,finished_at=NULL,health_status=NULL,heartbeat_at=NULL,
                    progress_json=NULL,health_updated_at=NULL,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (error, time.time(), repo_id, task_id, step_id),
            )

    def update_step_health(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        health_status: str,
        heartbeat_at: float | None,
        progress_json: str,
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE step_state
                SET health_status=?,heartbeat_at=?,progress_json=?,
                    health_updated_at=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (
                    health_status,
                    heartbeat_at,
                    progress_json,
                    now,
                    now,
                    repo_id,
                    task_id,
                    step_id,
                ),
            )

    def mark_step_skipped(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        reason: str,
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE step_state
                SET status='skipped',exit_code=NULL,last_error=?,
                    finished_at=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (
                    reason[-20000:],
                    now,
                    now,
                    repo_id,
                    task_id,
                    step_id,
                ),
            )

    def mark_step_succeeded(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        exit_code: int = 0,
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE step_state
                SET status='succeeded',exit_code=?,last_error=NULL,finished_at=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (exit_code, now, now, repo_id, task_id, step_id),
            )

    def mark_step_failed(
        self,
        repo_id: str,
        task_id: str,
        step_id: str,
        exit_code: int | None,
        error: str,
        *,
        status: str = "failed",
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE step_state
                SET status=?,exit_code=?,last_error=?,finished_at=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND step_id=?
                """,
                (status, exit_code, error[-20000:], now, now, repo_id, task_id, step_id),
            )

    def set_control(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO control_state(key,value,updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    def get_control(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM control_state WHERE key=?",
                (key,),
            ).fetchone()
            return default if row is None else str(row["value"])

    def set_scheduler_paused(self, paused: bool) -> None:
        self.set_control("scheduler_paused", "1" if paused else "0")

    def is_scheduler_paused(self) -> bool:
        return self.get_control("scheduler_paused", "0") == "1"

    def cancel_queued_task(self, repo_id: str, task_id: str) -> bool:
        """Cancel only work that has not started. Running jobs are never killed here."""
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='cancelled',next_retry_at=0,
                    last_error='cancelled from Salamanda dashboard',updated_at=?
                WHERE repo_id=? AND task_id=?
                  AND status IN ('pending','retry')
                  AND NOT EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=task_state.repo_id
                        AND s.task_id=task_state.task_id
                        AND s.status='running'
                  )
                """,
                (now, repo_id, task_id),
            )
            return cur.rowcount == 1

    def retry_publication_now(self, repo_id: str, task_id: str) -> bool:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET next_retry_at=0,updated_at=?
                WHERE repo_id=? AND task_id=? AND status='publish_pending'
                """,
                (now, repo_id, task_id),
            )
            return cur.rowcount == 1

    def snapshot(self) -> dict:
        with self._lock:
            repos = [dict(r) for r in self._conn.execute("SELECT * FROM repo_state ORDER BY repo_id")]
            tasks = [dict(r) for r in self._conn.execute("SELECT * FROM task_state ORDER BY updated_at DESC")]
            steps = [dict(r) for r in self._conn.execute("SELECT * FROM step_state ORDER BY updated_at DESC")]
            lifecycles = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM task_lifecycle ORDER BY updated_at DESC"
                )
            ]
            controls = {
                str(r["key"]): str(r["value"])
                for r in self._conn.execute("SELECT key,value FROM control_state ORDER BY key")
            }
            return {
                "repos": repos,
                "tasks": tasks,
                "steps": steps,
                "lifecycles": lifecycles,
                "controls": controls,
            }
