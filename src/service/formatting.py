from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def format_published_date(published_at: Any) -> str | None:
    """Format a Unix timestamp as compact UTC YYYY-MM-DD, or None if missing/invalid."""
    try:
        ts = float(published_at)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return None


def format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_compact_transcript(items: list[dict[str, Any]], *, merge_window_s: float = 15.0) -> str:
    """Merge short adjacent subtitle segments into compact `[MM:SS] ...` lines.

    Accepts both stored DB rows (`start_seconds`/`text`) and raw ASR/subtitle dicts (`from`/`content`).
    """
    if not items:
        return ""
    lines: list[str] = []
    first_ts = items[0].get("start_seconds")
    if first_ts is None:
        first_ts = items[0].get("from", 0.0)
    bucket_start = float(first_ts or 0.0)
    bucket_texts: list[str] = []
    for item in items:
        raw_ts = item.get("start_seconds")
        if raw_ts is None:
            raw_ts = item.get("from", 0.0)
        ts = float(raw_ts or 0.0)
        raw_text = item.get("text")
        if raw_text is None:
            raw_text = item.get("content", "")
        text = str(raw_text or "").strip()
        if not text:
            continue
        if bucket_texts and (ts - bucket_start >= merge_window_s or sum(len(t) for t in bucket_texts) >= 140):
            lines.append(f"[{format_mmss(bucket_start)}] {' '.join(bucket_texts)}")
            bucket_start = ts
            bucket_texts = [text]
        else:
            if not bucket_texts:
                bucket_start = ts
            bucket_texts.append(text)
    if bucket_texts:
        lines.append(f"[{format_mmss(bucket_start)}] {' '.join(bucket_texts)}")
    return "\n".join(lines)


def format_compact_comments(items: list[dict[str, Any]]) -> str:
    """Format comments into dense, high-signal lines without redundant metadata keys."""
    if not items:
        return ""
    lines: list[str] = []
    for idx, item in enumerate(items, start=1):
        tags: list[str] = []
        if item.get("is_pinned"):
            tags.append("PIN")
        if item.get("is_up"):
            tags.append("UP")
        if item.get("parent_id"):
            tags.append("reply")
        likes = int(item.get("like_count") or 0)
        replies = int(item.get("reply_count") or 0)
        if likes:
            tags.append(f"{likes}👍")
        if replies:
            tags.append(f"{replies}💬")
        prefix = f"#{idx}" + (f" [{' '.join(tags)}]" if tags else "")
        text = " ".join(str(item.get("text") or "").split())
        lines.append(f"{prefix} {text}")
    return "\n".join(lines)
