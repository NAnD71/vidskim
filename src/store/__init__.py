from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ..paths import Paths, normalize_session_id
from .evidence import EvidenceQueryMixin
from .schema import SESSION_TABLES, initialize_database
from .sessions import SessionCacheMixin

__all__ = ["SESSION_TABLES", "Store"]


class Store(SessionCacheMixin, EvidenceQueryMixin):
    def __init__(self, paths: Paths):
        self.paths = paths
        self.paths.ensure_base()
        self._initialize()
        self._prune_interval_seconds: float = 6 * 3600
        self._last_prune_at: float = self._now()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.paths.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as db:
            initialize_database(db)

    @staticmethod
    def _now() -> float:
        return time.time()

    def add_assessment(
        self, session_id: str, video_id: str, assessment: dict[str, Any]
    ) -> None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            db.execute(
                "INSERT INTO assessments(session_id, video_id, created_at, payload_json) VALUES (?, ?, ?, ?)",
                (session_id, video_id, self._now(), json.dumps(assessment, ensure_ascii=False)),
            )

    def finish(
        self,
        session_id: str,
        video_id: str,
        goal: str,
        summary: str,
        comment_review: str,
    ) -> None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            db.execute(
                "INSERT INTO summaries(session_id, video_id, created_at, goal, summary, comment_review) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, video_id, self._now(), goal, summary, comment_review),
            )

    def latest_summary(self, session_id: str, video_id: str) -> dict[str, Any] | None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM summaries WHERE session_id=? AND video_id=? ORDER BY created_at DESC LIMIT 1",
                (session_id, video_id),
            ).fetchone()
        return dict(row) if row else None

    def audit(
        self,
        session_id: str,
        action: str,
        purpose: str,
        credential_used: bool,
        detail: dict[str, Any] | None = None,
    ) -> None:
        session_id = normalize_session_id(session_id)
        safe_detail = {
            key: value
            for key, value in (detail or {}).items()
            if not any(secret in key.lower() for secret in ("cookie", "token", "key", "secret"))
        }
        with self._connect() as db:
            db.execute(
                "INSERT INTO audit(session_id, created_at, action, purpose, credential_used, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    self._now(),
                    action,
                    purpose,
                    int(credential_used),
                    json.dumps(safe_detail, ensure_ascii=False),
                ),
            )

    def create_job(
        self,
        job_id: str,
        session_id: str,
        video_id: str,
        depth: str,
        payload: dict[str, Any],
    ) -> None:
        now = self._now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO jobs(job_id, session_id, video_id, depth, status, created_at, started_at, payload_json) VALUES (?, ?, ?, ?, 'queued', ?, NULL, ?)",
                (job_id, session_id, video_id, depth, now, json.dumps(payload, ensure_ascii=False)),
            )

    def update_job(self, job_id: str, status: str, payload: dict[str, Any]) -> None:
        now = self._now()
        with self._connect() as db:
            current = db.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not current:
                raise KeyError(f"Unknown job: {job_id}")
            started = now if current["status"] == "queued" and status == "running" else None
            finished = now if status in {"succeeded", "failed", "timeout", "cancelled", "interrupted"} else None
            db.execute(
                """
                UPDATE jobs SET status=?, started_at=COALESCE(?, started_at),
                    finished_at=COALESCE(?, finished_at), payload_json=?
                WHERE job_id=?
                """,
                (status, started, finished, json.dumps(payload, ensure_ascii=False), job_id),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def list_jobs(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as db:
            if session_id:
                rows = db.execute(
                    "SELECT * FROM jobs WHERE session_id=? ORDER BY created_at DESC", (session_id,)
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def credential_events(self, session_id: str) -> list[dict[str, Any]]:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            rows = db.execute(
                "SELECT created_at, action, purpose, credential_used, detail_json FROM audit WHERE session_id=? AND credential_used=1 ORDER BY created_at DESC LIMIT 20",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]
