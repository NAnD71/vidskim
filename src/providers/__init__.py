"""Multi-platform video provider routing (Bilibili & YouTube)."""

from __future__ import annotations

from ..bilibili import extract_bvid
from .youtube import YouTubeClient, YouTubeError, extract_youtube_id, is_youtube_source

__all__ = [
    "YouTubeClient",
    "YouTubeError",
    "detect_platform",
    "extract_youtube_id",
    "is_youtube_source",
]


def detect_platform(source: str) -> str | None:
    """Detect whether a URL or video ID belongs to YouTube or Bilibili."""
    raw = (source or "").strip()
    if not raw:
        return None
    if is_youtube_source(raw):
        return "youtube"
    lower = raw.lower()
    if extract_bvid(raw) or "b23.tv" in lower or "bilibili.com" in lower:
        return "bilibili"
    return None
