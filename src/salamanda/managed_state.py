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
