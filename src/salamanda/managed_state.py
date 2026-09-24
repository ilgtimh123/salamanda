from __future__ import annotations

import time

from .state import StateDB


class ManagedStateDB(StateDB):
    """State extensions used by the dynamic Repository Manager.

    A repository suspension lives in the same SQLite database as task claims.
    `claim_task` checks it in the atomic UPDATE so a dashboard Remove/Disable
    cannot race a new pending task into `running` after the mutation starts.
    """

    @staticmethod
    def _suspend_key(repo_id: str) -> str:
        return f"repo_suspended:{repo_id}"

    def set_repo_suspended(self, repo_id: str, suspended: bool) -> None:
        self.set_control(self._suspend_key(repo_id), "1" if suspended else "0")

    def is_repo_suspended(self, repo_id: str) -> bool:
        return self.get_control(self._suspend_key(repo_id), "0") == "1"

    def mark_waiting_input(self, repo_id: str, task_id: str, reason: str) -> bool:
        """Fail closed before execution when local runtime input is unavailable.

        A prior preflight-only NEEDS_GPT row with zero step attempts is migrated
        back to a non-attempted waiting state. This repairs older Salamanda
        behavior without reopening real execution failures.
        """
        now = time.time()
        with self._lock, self._conn:
            task = self._conn.execute(
                "SELECT status,attempts,last_error FROM task_state WHERE repo_id=? AND task_id=?",
                (repo_id, task_id),
            ).fetchone()
            if task is None:
                return False
            status = str(task["status"])
            if status in {"running", "publish_pending", "completed", "cancelled", "spec_conflict"}:
                return False

            step_attempts = self._conn.execute(
                "SELECT COALESCE(SUM(attempts),0) AS n FROM step_state WHERE repo_id=? AND task_id=?",
                (repo_id, task_id),
            ).fetchone()
            no_step_started = int(step_attempts["n"] if step_attempts is not None else 0) == 0
            prior_error = str(task["last_error"] or "")
            migrate_preflight = (
                status == "needs_gpt"
                and no_step_started
                and "preflight failed" in prior_error.lower()
            )
            if status == "needs_gpt" and not migrate_preflight:
                return False

            attempts = 0 if migrate_preflight else int(task["attempts"])
            self._conn.execute(
                """
                UPDATE task_state
                SET status='waiting_input',attempts=?,next_retry_at=0,last_error=?,updated_at=?
                WHERE repo_id=? AND task_id=?
                """,
                (attempts, reason[-20000:], now, repo_id, task_id),
            )
            if migrate_preflight:
                self._conn.execute(
                    """
                    UPDATE step_state
                    SET status='pending',unit_name=NULL,exit_code=NULL,last_error=NULL,
                        started_at=NULL,finished_at=NULL,health_status=NULL,heartbeat_at=NULL,
                        progress_json=NULL,health_updated_at=NULL,updated_at=?
                    WHERE repo_id=? AND task_id=? AND attempts=0
                      AND status IN ('needs_gpt','failed')
                    """,
                    (now, repo_id, task_id),
                )
            return True

    def mark_input_ready(self, repo_id: str, task_id: str) -> bool:
        """Return a waiting task to pending after a later environment re-scan."""
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='pending',next_retry_at=0,last_error=NULL,updated_at=?
                WHERE repo_id=? AND task_id=? AND status='waiting_input'
                """,
                (now, repo_id, task_id),
            )
            return cur.rowcount == 1

    def claim_task(self, repo_id: str, task_id: str, max_attempts: int) -> int | None:
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT status,attempts
                FROM task_state
                WHERE repo_id=? AND task_id=?
                """,
                (repo_id, task_id),
            ).fetchone()
            if row is None or row["status"] not in {"pending", "retry"}:
                return None
            attempts = int(row["attempts"])
            if attempts >= max_attempts:
                return None
            next_attempt = attempts + 1
            suspend_key = self._suspend_key(repo_id)
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='running',attempts=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND status=?
                  AND NOT EXISTS (
                      SELECT 1 FROM control_state
                      WHERE key=? AND value='1'
                  )
                """,
                (
                    next_attempt,
                    time.time(),
                    repo_id,
                    task_id,
                    row["status"],
                    suspend_key,
                ),
            )
            if cur.rowcount != 1:
                return None
            return next_attempt
