from __future__ import annotations

import sqlite3

SESSION_TABLES = (
    "videos",
    "segments",
    "segments_fts",
    "comments",
    "comments_fts",
    "assessments",
    "summaries",
    "evidences",
    "evidences_fts",
    "audit",
    "jobs",
)


def initialize_database(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                created_at REAL NOT NULL,
                last_used REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS videos (
                session_id TEXT NOT NULL,
                id TEXT NOT NULL,
                bvid TEXT NOT NULL,
                aid INTEGER,
                cid INTEGER,
                page INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                transcript_status TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, id)
            );
            CREATE TABLE IF NOT EXISTS segments (
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                start_seconds REAL NOT NULL,
                end_seconds REAL NOT NULL,
                text TEXT NOT NULL,
                PRIMARY KEY (session_id, video_id, seq)
            );
            CREATE TABLE IF NOT EXISTS comments (
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                parent_id TEXT,
                like_count INTEGER NOT NULL,
                is_pinned INTEGER NOT NULL,
                is_up INTEGER NOT NULL,
                created_at REAL,
                text TEXT NOT NULL,
                reply_count INTEGER NOT NULL,
                PRIMARY KEY (session_id, video_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS assessments (
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS summaries (
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                goal TEXT NOT NULL,
                summary TEXT NOT NULL,
                comment_review TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidences (
                id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                start_seconds REAL,
                end_seconds REAL,
                text TEXT NOT NULL,
                meta_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, video_id, id)
            );
            CREATE INDEX IF NOT EXISTS idx_evidences_video
                ON evidences(session_id, video_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                action TEXT NOT NULL,
                purpose TEXT NOT NULL,
                credential_used INTEGER NOT NULL,
                detail_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_segments_video
                ON segments(session_id, video_id, start_seconds);
            CREATE INDEX IF NOT EXISTS idx_comments_video
                ON comments(session_id, video_id, like_count DESC);
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                depth TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_session
                ON jobs(session_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_session
                ON audit(session_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS public_videos (
                video_id TEXT PRIMARY KEY,
                metadata_json TEXT NOT NULL,
                transcript_status TEXT NOT NULL,
                segments_json TEXT NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
                session_id UNINDEXED,
                video_id UNINDEXED,
                seq UNINDEXED,
                tokens
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS comments_fts USING fts5(
                session_id UNINDEXED,
                video_id UNINDEXED,
                comment_id UNINDEXED,
                tokens
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS evidences_fts USING fts5(
                session_id UNINDEXED,
                video_id UNINDEXED,
                evidence_id UNINDEXED,
                tokens
            );
            """
        )
