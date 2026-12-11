from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..paths import normalize_session_id, session_key
from .schema import SESSION_TABLES


class SessionCacheMixin:
    def touch_session(self, session_id: str | None, ttl_days: int = 7) -> str:
        session_id = normalize_session_id(session_id)
        now = self._now()
        path = self.paths.ensure_session(session_id)
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO sessions(id, path, created_at, last_used, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_used=excluded.last_used,
                    expires_at=excluded.expires_at
                """,
                (session_id, str(path), now, now, now + ttl_days * 86400),
            )
        interval = getattr(self, "_prune_interval_seconds", 6 * 3600)
        last_prune = getattr(self, "_last_prune_at", 0.0)
        if now - last_prune >= interval:
            self._last_prune_at = now
            try:
                self.prune_expired()
            except Exception:
                pass
        return session_id

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM sessions ORDER BY last_used DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_session(self, session_id: str) -> dict[str, Any]:
        session_id = normalize_session_id(session_id)
        path = self.paths.session(session_id)
        with self._connect() as db:
            row = db.execute("SELECT path FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row:
            candidate = Path(row["path"]).resolve()
            self._assert_session_path(candidate)
            path = candidate
        self._assert_session_path(path.resolve())
        # If Windows reports a locked file, keep metadata so the deletion can
        # be retried by the lifecycle plugin or TTL cleaner.
        if path.exists():
            shutil.rmtree(path)
        with self._connect() as db:
            for table in SESSION_TABLES:
                db.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
            db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        return {"session_id": session_id, "cache_key": session_key(session_id), "deleted": True}

    def fork_session(self, parent_id: str, child_id: str, ttl_days: int = 7) -> dict[str, Any]:
        parent_id = normalize_session_id(parent_id)
        child_id = normalize_session_id(child_id)
        if parent_id == child_id:
            raise ValueError("A fork must have a different session ID")
        with self._connect() as db:
            existing = db.execute("SELECT 1 FROM sessions WHERE id=?", (child_id,)).fetchone()
        if existing:
            return {
                "parent_id": parent_id,
                "session_id": child_id,
                "forked": False,
                "already_exists": True,
            }
        self.touch_session(parent_id, ttl_days=ttl_days)
        self.touch_session(child_id, ttl_days=ttl_days)
        source = self.paths.session(parent_id)
        target = self.paths.session(child_id)
        if source.exists():
            self._copy_session_tree(source, target)
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO videos SELECT ?, id, bvid, aid, cid, page, title, url, metadata_json, transcript_status, created_at FROM videos WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO segments SELECT ?, video_id, seq, start_seconds, end_seconds, text FROM segments WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO comments SELECT ?, video_id, comment_id, parent_id, like_count, is_pinned, is_up, created_at, text, reply_count FROM comments WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT INTO assessments SELECT ?, video_id, created_at, payload_json FROM assessments WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT INTO summaries SELECT ?, video_id, created_at, goal, summary, comment_review FROM summaries WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO evidences SELECT id, ?, video_id, kind, start_seconds, end_seconds, text, meta_json, created_at FROM evidences WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT INTO segments_fts(session_id, video_id, seq, tokens) SELECT ?, video_id, seq, tokens FROM segments_fts WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT INTO comments_fts(session_id, video_id, comment_id, tokens) SELECT ?, video_id, comment_id, tokens FROM comments_fts WHERE session_id=?",
                (child_id, parent_id),
            )
            db.execute(
                "INSERT INTO evidences_fts(session_id, video_id, evidence_id, tokens) SELECT ?, video_id, evidence_id, tokens FROM evidences_fts WHERE session_id=?",
                (child_id, parent_id),
            )
        return {"parent_id": parent_id, "session_id": child_id, "forked": True}

    def _assert_session_path(self, path: Path) -> None:
        root = self.paths.sessions.resolve()
        path.relative_to(root)
        if path == root:
            raise ValueError("Refusing to delete the session root")

    def _walk_session_tree(self, directory: Path) -> Iterator[Path]:
        for item in directory.iterdir():
            if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                continue
            yield item
            if item.is_dir():
                yield from self._walk_session_tree(item)

    def _copy_session_tree(self, source: Path, target: Path) -> None:
        for item in self._walk_session_tree(source):
            relative = item.relative_to(source)
            destination = target / relative
            if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                continue
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            if item.name.endswith(("-wal", "-shm")):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if item.suffix in {".db", ".sqlite", ".sqlite3"}:
                source_db = sqlite3.connect(item)
                target_db = sqlite3.connect(destination)
                try:
                    source_db.backup(target_db)
                finally:
                    target_db.close()
                    source_db.close()
            else:
                shutil.copy2(item, destination)

    def delete_many(self, session_ids: list[str]) -> dict[str, Any]:
        deleted: list[str] = []
        errors: dict[str, str] = {}
        for session_id in session_ids:
            try:
                self.delete_session(session_id)
                deleted.append(normalize_session_id(session_id))
            except OSError as error:
                errors[session_id] = str(error)
        return {"deleted": deleted, "errors": errors}

    def prune_expired(self) -> dict[str, Any]:
        now = self._now()
        self._last_prune_at = now
        with self._connect() as db:
            ids = [
                row["id"]
                for row in db.execute("SELECT id FROM sessions WHERE expires_at < ?", (now,))
            ]
            db.execute("DELETE FROM public_videos WHERE expires_at < ?", (now,))
        return self.delete_many(ids)

    def get_public_video(self, video_id: str) -> dict[str, Any] | None:
        now = self._now()
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM public_videos WHERE video_id=? AND expires_at >= ?",
                (video_id, now),
            ).fetchone()
        if not row:
            return None
        return {
            "video_id": row["video_id"],
            "metadata": json.loads(row["metadata_json"]),
            "transcript_status": row["transcript_status"],
            "segments": json.loads(row["segments_json"]),
            "updated_at": row["updated_at"],
        }

    def save_public_video(
        self,
        video_id: str,
        metadata: dict[str, Any],
        transcript_status: str,
        segments: list[dict[str, Any]],
        ttl_days: int = 7,
    ) -> None:
        now = self._now()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO public_videos(video_id, metadata_json, transcript_status, segments_json, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    metadata_json=excluded.metadata_json,
                    transcript_status=excluded.transcript_status,
                    segments_json=excluded.segments_json,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
                """,
                (
                    video_id,
                    json.dumps(metadata, ensure_ascii=False),
                    transcript_status,
                    json.dumps(segments, ensure_ascii=False),
                    now,
                    now + ttl_days * 86400,
                ),
            )

    def update_public_segments(
        self, video_id: str, segments: list[dict[str, Any]], ttl_days: int = 7
    ) -> None:
        now = self._now()
        with self._connect() as db:
            db.execute(
                """
                UPDATE public_videos
                SET transcript_status='available', segments_json=?, updated_at=?, expires_at=?
                WHERE video_id=?
                """,
                (json.dumps(segments, ensure_ascii=False), now, now + ttl_days * 86400, video_id),
            )

    def clear_public_cache(self) -> int:
        with self._connect() as db:
            cursor = db.execute("DELETE FROM public_videos")
            return cursor.rowcount

    def public_cache_count(self) -> int:
        with self._connect() as db:
            return int(db.execute("SELECT COUNT(*) AS count FROM public_videos").fetchone()["count"])
