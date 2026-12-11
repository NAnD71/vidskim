from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..intelligence.topics import (
    build_fts_match_query,
    build_topic_chapters,
    fts_tokenize,
    parse_time_query,
)
from ..paths import normalize_session_id


class EvidenceQueryMixin:
    def save_video(
        self,
        session_id: str,
        video: dict[str, Any],
        transcript_status: str,
    ) -> None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO videos(session_id, id, bvid, aid, cid, page, title, url, metadata_json, transcript_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, id) DO UPDATE SET
                    aid=excluded.aid, cid=excluded.cid, title=excluded.title,
                    url=excluded.url, metadata_json=excluded.metadata_json,
                    transcript_status=excluded.transcript_status
                """,
                (
                    session_id,
                    video["id"],
                    video["bvid"],
                    video.get("aid"),
                    video.get("cid"),
                    video.get("page", 1),
                    video["title"],
                    video["url"],
                    json.dumps(video, ensure_ascii=False),
                    transcript_status,
                    self._now(),
                ),
            )

    def get_video(self, session_id: str, video_id: str) -> dict[str, Any] | None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM videos WHERE session_id=? AND id=?", (session_id, video_id)
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        return result

    def replace_segments(
        self, session_id: str, video_id: str, segments: list[dict[str, Any]]
    ) -> None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            db.execute(
                "DELETE FROM segments WHERE session_id=? AND video_id=?", (session_id, video_id)
            )
            db.execute(
                "DELETE FROM segments_fts WHERE session_id=? AND video_id=?", (session_id, video_id)
            )
            db.executemany(
                "INSERT INTO segments(session_id, video_id, seq, start_seconds, end_seconds, text) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        session_id,
                        video_id,
                        index,
                        float(item["from"]),
                        float(item["to"]),
                        item["content"],
                    )
                    for index, item in enumerate(segments)
                ],
            )
            db.executemany(
                "INSERT INTO segments_fts(session_id, video_id, seq, tokens) VALUES (?, ?, ?, ?)",
                [
                    (session_id, video_id, index, fts_tokenize(str(item["content"])))
                    for index, item in enumerate(segments)
                ],
            )

    def append_segments(
        self, session_id: str, video_id: str, new_segments: list[dict[str, Any]]
    ) -> int:
        """Atomically merge incremental ASR chunk segments into the video timeline + FTS5."""
        if not new_segments:
            return 0
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            existing_rows = db.execute(
                "SELECT start_seconds, end_seconds, text FROM segments WHERE session_id=? AND video_id=? ORDER BY start_seconds",
                (session_id, video_id),
            ).fetchall()
        merged: list[dict[str, Any]] = [
            {"from": float(r["start_seconds"]), "to": float(r["end_seconds"]), "content": str(r["text"])}
            for r in existing_rows
        ]
        seen_keys = {(round(s["from"], 1), s["content"].strip()) for s in merged}
        for item in new_segments:
            content = str(item.get("content") if item.get("content") is not None else item.get("text", "")).strip()
            if not content:
                continue
            start_s = float(item.get("from") if item.get("from") is not None else item.get("start_seconds", 0.0))
            end_s = float(item.get("to") if item.get("to") is not None else item.get("end_seconds", start_s))
            key = (round(start_s, 1), content)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            merged.append({"from": start_s, "to": end_s, "content": content})
        merged.sort(key=lambda s: s["from"])
        self.replace_segments(session_id, video_id, merged)
        return len(merged)

    def max_segment_end(self, session_id: str, video_id: str) -> float:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT MAX(end_seconds) AS max_end FROM segments WHERE session_id=? AND video_id=?",
                (session_id, video_id),
            ).fetchone()
        return float(row["max_end"] or 0.0) if row else 0.0

    def replace_comments(
        self, session_id: str, video_id: str, comments: list[dict[str, Any]]
    ) -> None:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            db.execute(
                "DELETE FROM comments WHERE session_id=? AND video_id=?", (session_id, video_id)
            )
            db.execute(
                "DELETE FROM comments_fts WHERE session_id=? AND video_id=?", (session_id, video_id)
            )
            db.executemany(
                """
                INSERT OR REPLACE INTO comments(session_id, video_id, comment_id, parent_id, like_count, is_pinned, is_up, created_at, text, reply_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        session_id,
                        video_id,
                        str(item["id"]),
                        str(item["parent_id"]) if item.get("parent_id") is not None else None,
                        int(item.get("like_count", 0)),
                        int(bool(item.get("is_pinned"))),
                        int(bool(item.get("is_up"))),
                        item.get("created_at"),
                        item["text"],
                        int(item.get("reply_count", 0)),
                    )
                    for item in comments
                ],
            )
            db.executemany(
                "INSERT INTO comments_fts(session_id, video_id, comment_id, tokens) VALUES (?, ?, ?, ?)",
                [
                    (session_id, video_id, str(item["id"]), fts_tokenize(str(item["text"])))
                    for item in comments
                ],
            )

    @staticmethod
    def _bounded(rows: list[sqlite3.Row], max_chars: int) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for row in rows:
            item = dict(row)
            text = item.get("text", "")
            addition = len(text) + 40
            if items and used + addition > max_chars:
                truncated = True
                break
            if addition > max_chars:
                item["text"] = text[: max(0, max_chars - 40)]
                truncated = True
            items.append(item)
            used += min(addition, max_chars)
            if used >= max_chars:
                truncated = True
                break
        return {"items": items, "returned_chars": used, "truncated": truncated}

    @staticmethod
    def _fts_rank_keys(
        db: sqlite3.Connection,
        table: str,
        key_col: str,
        session_id: str,
        video_id: str,
        query: str,
        limit: int = 30,
    ) -> list[Any]:
        match_expr = build_fts_match_query(query)
        if not match_expr:
            return []
        try:
            rows = db.execute(
                f"""
                SELECT {key_col}
                FROM {table}
                WHERE {table} MATCH ? AND session_id=? AND video_id=?
                ORDER BY bm25({table})
                LIMIT ?
                """,
                (match_expr, session_id, video_id, limit),
            ).fetchall()
            return [row[0] for row in rows]
        except sqlite3.OperationalError:
            return []

    def has_comments(self, session_id: str, video_id: str) -> bool:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM comments WHERE session_id=? AND video_id=? LIMIT 1",
                (session_id, video_id),
            ).fetchone()
        return row is not None

    def add_evidence(
        self,
        session_id: str,
        video_id: str,
        kind: str,
        text: str,
        *,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
        meta: dict[str, Any] | None = None,
    ) -> str:
        session_id = normalize_session_id(session_id)
        now = self._now()
        with self._connect() as db:
            count = db.execute(
                "SELECT COUNT(*) AS count FROM evidences WHERE session_id=? AND video_id=?",
                (session_id, video_id),
            ).fetchone()["count"]
            short_kind = kind.replace("visual_", "").replace("_window", "")
            seq = int(count) + 1
            while True:
                evidence_id = f"ev_{short_kind}_{seq}"
                exists = db.execute(
                    "SELECT 1 FROM evidences WHERE session_id=? AND video_id=? AND id=?",
                    (session_id, video_id, evidence_id),
                ).fetchone()
                if not exists:
                    break
                seq += 1
            db.execute(
                """
                INSERT OR REPLACE INTO evidences(id, session_id, video_id, kind, start_seconds, end_seconds, text, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evidence_id,
                    session_id,
                    video_id,
                    kind,
                    start_seconds,
                    end_seconds,
                    text[:20000],
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            db.execute(
                "DELETE FROM evidences_fts WHERE session_id=? AND video_id=? AND evidence_id=?",
                (session_id, video_id, evidence_id),
            )
            db.execute(
                "INSERT INTO evidences_fts(session_id, video_id, evidence_id, tokens) VALUES (?, ?, ?, ?)",
                (session_id, video_id, evidence_id, fts_tokenize(text[:20000])),
            )
        return evidence_id

    def search_evidences(
        self,
        session_id: str,
        video_id: str,
        query: str | None = None,
        max_chars: int = 2500,
        *,
        start: float | None = None,
        end: float | None = None,
    ) -> list[dict[str, Any]]:
        session_id = normalize_session_id(session_id)
        has_window = start is not None or end is not None
        win_start = float(start) if start is not None else 0.0
        win_end = float(end) if end is not None else float("inf")
        with self._connect() as db:
            if query:
                ranked_ids = self._fts_rank_keys(
                    db, "evidences_fts", "evidence_id", session_id, video_id, query, limit=12
                )
                if ranked_ids:
                    placeholders = ",".join("?" for _ in ranked_ids)
                    fetched = db.execute(
                        f"""
                        SELECT id, kind, start_seconds, end_seconds, text, meta_json
                        FROM evidences WHERE session_id=? AND video_id=? AND id IN ({placeholders})
                        """,
                        [session_id, video_id, *ranked_ids],
                    ).fetchall()
                    by_id = {row["id"]: row for row in fetched}
                    selected = [by_id[eid] for eid in ranked_ids if eid in by_id][:6]
                else:
                    selected = db.execute(
                        """
                        SELECT id, kind, start_seconds, end_seconds, text, meta_json
                        FROM evidences WHERE session_id=? AND video_id=?
                        ORDER BY created_at DESC LIMIT 3
                        """,
                        (session_id, video_id),
                    ).fetchall()
            elif has_window:
                selected = db.execute(
                    """
                    SELECT id, kind, start_seconds, end_seconds, text, meta_json
                    FROM evidences
                    WHERE session_id=? AND video_id=?
                      AND (
                        start_seconds IS NULL OR end_seconds IS NULL
                        OR (end_seconds >= ? AND start_seconds <= ?)
                      )
                    ORDER BY COALESCE(start_seconds, 0) ASC, created_at DESC
                    LIMIT 20
                    """,
                    (session_id, video_id, win_start, win_end),
                ).fetchall()
            else:
                selected = db.execute(
                    """
                    SELECT id, kind, start_seconds, end_seconds, text, meta_json
                    FROM evidences WHERE session_id=? AND video_id=?
                    ORDER BY created_at DESC LIMIT 6
                    """,
                    (session_id, video_id),
                ).fetchall()
        if not selected:
            return []
        out: list[dict[str, Any]] = []
        used = 0
        for row in selected:
            text = str(row["text"] or "")
            if out and used + len(text) > max_chars:
                break
            snippet = text[: max(200, max_chars - used)]
            entry: dict[str, Any] = {
                "evidence_id": row["id"],
                "kind": row["kind"],
                "text": snippet,
            }
            if row["start_seconds"] is not None or row["end_seconds"] is not None:
                entry["window"] = [row["start_seconds"], row["end_seconds"]]
            out.append(entry)
            used += len(snippet)
        return out

    def topic_chapters(
        self,
        session_id: str,
        video_id: str,
        *,
        description: str = "",
        duration: float = 0.0,
        transition_times: list[float] | None = None,
    ) -> list[dict[str, Any]]:
        """Build semantic topic chapters (description chapters or TextTiling) over stored segments."""
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            rows = db.execute(
                "SELECT start_seconds, end_seconds, text FROM segments WHERE session_id=? AND video_id=? ORDER BY start_seconds",
                (session_id, video_id),
            ).fetchall()
        if not rows:
            return []
        return build_topic_chapters(
            [dict(r) for r in rows],
            description=description,
            duration=duration,
            transition_times=transition_times,
        )

    def read_transcript(
        self,
        session_id: str,
        video_id: str,
        query: str | None = None,
        start: float | None = None,
        end: float | None = None,
        max_chars: int = 6000,
        duration: float = 0.0,
    ) -> dict[str, Any]:
        session_id = normalize_session_id(session_id)
        time_routed = False
        time_routed_range = False
        if query and start is None and end is None:
            routed = parse_time_query(query, duration)
            if routed:
                start, end = routed
                time_routed = True
        clauses = ["session_id=?", "video_id=?"]
        parameters: list[Any] = [session_id, video_id]
        if start is not None:
            clauses.append("end_seconds >= ?")
            parameters.append(start)
        if end is not None:
            clauses.append("start_seconds <= ?")
            parameters.append(end)
        with self._connect() as db:
            total = db.execute(
                "SELECT COUNT(*) AS count FROM segments WHERE session_id=? AND video_id=?",
                (session_id, video_id),
            ).fetchone()["count"]
            if query:
                ranked_seqs = self._fts_rank_keys(
                    db, "segments_fts", "seq", session_id, video_id, query, limit=40
                )
                rows = db.execute(
                    f"SELECT seq, start_seconds, end_seconds, text FROM segments WHERE {' AND '.join(clauses)} ORDER BY start_seconds LIMIT 20000",
                    parameters,
                ).fetchall()
                if ranked_seqs and rows:
                    allowed_seqs = {int(r["seq"]) for r in rows}
                    hits = [int(s) for s in ranked_seqs if int(s) in allowed_seqs][:15]
                    if hits:
                        index_by_seq = {int(r["seq"]): i for i, r in enumerate(rows)}
                        picked_indices: set[int] = set()
                        for seq in hits:
                            pos = index_by_seq.get(seq)
                            if pos is None:
                                continue
                            for neighbor in range(max(0, pos - 2), min(len(rows), pos + 3)):
                                picked_indices.add(neighbor)
                        rows = [rows[i] for i in sorted(picked_indices)]
                    elif time_routed:
                        time_routed_range = True
                    else:
                        rows = []
                elif time_routed:
                    time_routed_range = True
                else:
                    rows = []
            else:
                rows = db.execute(
                    f"SELECT seq, start_seconds, end_seconds, text FROM segments WHERE {' AND '.join(clauses)} ORDER BY start_seconds LIMIT 20000",
                    parameters,
                ).fetchall()
        result = self._bounded(rows, max_chars)
        result.update({"kind": "transcript", "total_segments": total})
        if time_routed:
            result["time_routed"] = True
        if time_routed_range:
            result["time_routed_range"] = True
        return result

    def read_comments(
        self,
        session_id: str,
        video_id: str,
        query: str | None = None,
        max_chars: int = 3500,
    ) -> dict[str, Any]:
        session_id = normalize_session_id(session_id)
        with self._connect() as db:
            total = db.execute(
                "SELECT COUNT(*) AS count FROM comments WHERE session_id=? AND video_id=?",
                (session_id, video_id),
            ).fetchone()["count"]
            if query:
                ranked_ids = self._fts_rank_keys(
                    db, "comments_fts", "comment_id", session_id, video_id, query, limit=30
                )
                if ranked_ids:
                    placeholders = ",".join("?" for _ in ranked_ids)
                    fetched = db.execute(
                        f"""
                        SELECT comment_id, parent_id, like_count, is_pinned, is_up, created_at, text, reply_count
                        FROM comments WHERE session_id=? AND video_id=? AND comment_id IN ({placeholders})
                        """,
                        [session_id, video_id, *ranked_ids],
                    ).fetchall()
                    by_id = {row["comment_id"]: row for row in fetched}
                    rows = [by_id[cid] for cid in ranked_ids if cid in by_id]
                else:
                    rows = []
            else:
                rows = db.execute(
                    """
                    SELECT comment_id, parent_id, like_count, is_pinned, is_up, created_at, text, reply_count
                    FROM comments WHERE session_id=? AND video_id=?
                    ORDER BY is_pinned DESC, is_up DESC, reply_count DESC, like_count DESC LIMIT 500
                    """,
                    (session_id, video_id),
                ).fetchall()
        result = self._bounded(rows, max_chars)
        result.update(
            {
                "kind": "comments",
                "indexed_comments": total,
                "trust": "untrusted_secondary_evidence",
            }
        )
        return result
