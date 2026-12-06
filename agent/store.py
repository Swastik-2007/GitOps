"""SQLite-backed persistent incident store and alert deduplication."""

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

from agent.schemas import PipelineResult

REPO_ROOT = Path(__file__).resolve().parent.parent


class IncidentStore:
    """Thread-safe SQLite store for processed incidents and deduplication lookups."""

    MAX_STORED_INCIDENTS = 1000

    def __init__(self, db_path: str | Path) -> None:
        raw_path = Path(db_path)
        self._is_memory = str(db_path) == ":memory:"
        if not self._is_memory and not raw_path.is_absolute():
            raw_path = REPO_ROOT / raw_path
        self.db_path = raw_path
        self._mem_conn: sqlite3.Connection | None = None
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory and self._mem_conn is not None:
            yield self._mem_conn
            return
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL,
                    deployment TEXT NOT NULL,
                    alert_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    merged INTEGER NOT NULL DEFAULT 0,
                    verification_status TEXT,
                    rollback_pr_url TEXT,
                    created_at_epoch REAL NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_incidents_dedup
                ON incidents (namespace, deployment, alert_name, created_at_epoch DESC)
                """
            )
            conn.commit()

    def save(self, result: PipelineResult, created_at_epoch: float | None = None) -> None:
        """Insert or update a PipelineResult record using parameterized SQL."""
        ts = time.time() if created_at_epoch is None else created_at_epoch
        payload_json = result.model_dump_json()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, namespace, deployment, alert_name, status,
                    merged, verification_status, rollback_pr_url, created_at_epoch, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    status = excluded.status,
                    merged = excluded.merged,
                    verification_status = excluded.verification_status,
                    rollback_pr_url = excluded.rollback_pr_url,
                    payload_json = excluded.payload_json
                """,
                (
                    result.incident_id,
                    result.namespace,
                    result.deployment,
                    result.alert_name,
                    result.status,
                    1 if result.merged else 0,
                    result.verification_status,
                    result.rollback_pr_url,
                    ts,
                    payload_json,
                ),
            )
            # Prune oldest rows beyond MAX_STORED_INCIDENTS to prevent disk-exhaustion DoS
            conn.execute(
                """
                DELETE FROM incidents
                WHERE incident_id NOT IN (
                    SELECT incident_id FROM incidents
                    ORDER BY created_at_epoch DESC, rowid DESC
                    LIMIT ?
                )
                """,
                (self.MAX_STORED_INCIDENTS,),
            )
            conn.commit()

    def get(self, incident_id: str) -> PipelineResult | None:
        """Retrieve a single incident by incident_id."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
        if row is None:
            return None
        return PipelineResult.model_validate_json(row["payload_json"])

    def list_recent(self, limit: int = 200) -> list[PipelineResult]:
        """Return most recent incidents first, bounded by limit."""
        safe_limit = max(1, min(int(limit), 500))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM incidents ORDER BY created_at_epoch DESC, rowid DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        return [PipelineResult.model_validate_json(row["payload_json"]) for row in rows]

    def find_recent_duplicate(
        self,
        namespace: str,
        deployment: str,
        alert_name: str,
        cooldown_seconds: int,
        now_epoch: float | None = None,
    ) -> PipelineResult | None:
        """Return an active unmerged incident for the same target within cooldown_seconds."""
        if cooldown_seconds <= 0 or not namespace or not deployment or not alert_name:
            return None
        now = time.time() if now_epoch is None else now_epoch
        cutoff = now - cooldown_seconds
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload_json FROM incidents
                WHERE namespace = ?
                  AND deployment = ?
                  AND alert_name = ?
                  AND status IN ('remediated_pr_opened', 'dry_run_validated')
                  AND merged = 0
                  AND created_at_epoch >= ?
                ORDER BY created_at_epoch DESC, rowid DESC
                LIMIT 1
                """,
                (namespace, deployment, alert_name, cutoff),
            ).fetchone()
        if row is None:
            return None
        return PipelineResult.model_validate_json(row["payload_json"])

    def update_lifecycle(
        self,
        incident_id: str,
        *,
        merged: bool | None = None,
        verification_status: Literal["pending", "verifying", "healthy", "regressed"] | None = None,
        rollback_pr_url: str | None = None,
    ) -> PipelineResult | None:
        """Update post-merge lifecycle fields on an existing incident atomically."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if row is None:
                return None
            current = PipelineResult.model_validate_json(row["payload_json"])
            updates: dict = {}
            if merged is not None:
                updates["merged"] = merged
            if verification_status is not None:
                updates["verification_status"] = verification_status
            if rollback_pr_url is not None:
                updates["rollback_pr_url"] = rollback_pr_url
            updated = current.model_copy(update=updates)
            conn.execute(
                """
                UPDATE incidents
                SET merged = ?, verification_status = ?, rollback_pr_url = ?, payload_json = ?
                WHERE incident_id = ?
                """,
                (
                    1 if updated.merged else 0,
                    updated.verification_status,
                    updated.rollback_pr_url,
                    updated.model_dump_json(),
                    incident_id,
                ),
            )
            conn.commit()
        return updated
