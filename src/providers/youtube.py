"""YouTube provider backed by portable yt-dlp + zero-download subtitle/heatmap/chapter parsing."""

from __future__ import annotations

import asyncio
import datetime
import html
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ..paths import Paths, executable_name

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_URL_PATTERNS = (
    re.compile(r"(?:youtube\.com/watch\?(?:[^#\s]*&)?v=)([A-Za-z0-9_-]{11})", re.IGNORECASE),
    re.compile(r"(?:youtu\.be/)([A-Za-z0-9_-]{11})", re.IGNORECASE),
    re.compile(r"(?:youtube\.com/(?:shorts|live|embed)/)([A-Za-z0-9_-]{11})", re.IGNORECASE),
    re.compile(r"^yt[:_]([A-Za-z0-9_-]{11})$", re.IGNORECASE),
)
_VTT_TIME_RE = re.compile(
    r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


class YouTubeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def extract_youtube_id(source: str) -> str | None:
    raw = (source or "").strip()
    if not raw:
        return None
    for pattern in _YT_URL_PATTERNS:
        match = pattern.search(raw)
        if match:
            return match.group(1)
    return None


def is_youtube_source(source: str) -> bool:
    raw = (source or "").strip()
    if not raw:
        return False
    if extract_youtube_id(raw):
        return True
    lower = raw.lower()
    return "youtube.com" in lower or "youtu.be" in lower


def _parse_upload_date(upload_date: str | None) -> float | None:
    if not upload_date or len(upload_date) != 8 or not upload_date.isdigit():
        return None
    try:
        dt = datetime.datetime(
            int(upload_date[0:4]),
            int(upload_date[4:6]),
            int(upload_date[6:8]),
            tzinfo=datetime.UTC,
        )
        return dt.timestamp()
    except ValueError:
        return None


def _hms_to_seconds(h: str | None, m: str, s: str, ms: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _append_cue(segments: list[dict[str, Any]], start: float, end: float, text: str) -> None:
    start, end = round(start, 3), round(end, 3)
    if end <= start:
        return
    if segments:
        prev = segments[-1]
        if prev["content"] == text and prev["from"] <= start <= prev["to"]:
            prev["to"] = max(prev["to"], end)
            return
    segments.append({"from": start, "to": end, "content": text})


def parse_vtt_subtitles(raw_vtt: str) -> list[dict[str, Any]]:
    """Parse WebVTT subtitle text into deduplicated [{from, to, content}] segments."""
    segments: list[dict[str, Any]] = []
    lines = raw_vtt.splitlines()
    idx = 0
    while idx < len(lines):
        match = _VTT_TIME_RE.search(lines[idx])
        if not match:
            idx += 1
            continue
        start_s = _hms_to_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
        end_s = _hms_to_seconds(match.group(5), match.group(6), match.group(7), match.group(8))
        idx += 1
        text_lines: list[str] = []
        while idx < len(lines) and lines[idx].strip():
            cleaned = html.unescape(_HTML_TAG_RE.sub("", lines[idx])).strip()
            if cleaned and (not text_lines or cleaned != text_lines[-1]):
                text_lines.append(cleaned)
            idx += 1
        content = " ".join(text_lines).strip()
        if not content:
            continue
        _append_cue(segments, start_s, end_s, content)
    return segments


def parse_json3_subtitles(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse YouTube json3 timedtext payload into [{from, to, content}] segments."""
    segments: list[dict[str, Any]] = []
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list):
            continue
        text = "".join(str(part.get("utf8") or "") for part in segs if isinstance(part, dict))
        text = " ".join(html.unescape(text).split()).strip()
        if not text:
            continue
        start_ms = float(event.get("tStartMs") or 0.0)
        duration = event.get("dDurationMs")
        dur_ms = 2000.0 if duration is None else float(duration)
        _append_cue(segments, start_ms / 1000.0, (start_ms + dur_ms) / 1000.0, text)
    return segments


def extract_heatmap_spikes(
    heatmap: list[dict[str, Any]] | None,
    *,
    duration: float = 0.0,
    threshold: float = 0.72,
    max_spikes: int = 5,
) -> list[dict[str, Any]]:
    """Convert YouTube 'Most Replayed' heatmap peaks into planner spike windows."""
    if not heatmap:
        return []
    peaks: list[dict[str, Any]] = []
    for bucket in heatmap:
        if not isinstance(bucket, dict):
            continue
        val = float(bucket.get("value") or 0.0)
        if val < threshold:
            continue
        start_s = float(bucket.get("start_time") or 0.0)
        end_s = float(bucket.get("end_time") or start_s + 10.0)
        if duration > 0 and start_s > duration:
            continue
        peaks.append({"start": start_s, "end": end_s, "value": val})
    if not peaks:
        return []

    peaks.sort(key=lambda item: item["start"])
    merged: list[dict[str, Any]] = []
    for peak in peaks:
        if merged and peak["start"] <= merged[-1]["end"] + 12.0 and (peak["end"] - merged[-1]["start"]) <= 60.0:
            merged[-1]["end"] = max(merged[-1]["end"], peak["end"])
            merged[-1]["value"] = max(merged[-1]["value"], peak["value"])
        else:
            merged.append(dict(peak))

    merged.sort(key=lambda item: item["value"], reverse=True)
    out: list[dict[str, Any]] = []
    for item in merged[:max_spikes]:
        win_start = max(0, int(item["start"]) - 5)
        win_end = int(item["end"]) + 8
        if duration > 0:
            win_end = min(int(duration), win_end)
        out.append(
            {
                "start": win_start,
                "end": max(win_start + 8, win_end),
                "score": round(min(1.0, item["value"]), 3),
                "intensity": round(item["value"], 3),
                "source": "heatmap_spike",
            }
        )
    out.sort(key=lambda item: item["start"])
    return out


def _pick_subtitle_track(
    subtitles: dict[str, Any] | None,
    auto_captions: dict[str, Any] | None,
) -> tuple[str, str, str, bool] | None:
    """Select best (lang, ext, url, is_auto) preferring manual captions and json3/vtt."""
    preferred_langs = ("zh-Hans", "zh-CN", "zh", "zh-Hant", "en", "en-US", "en-GB", "en-orig")
    preferred_exts = ("json3", "vtt")

    def _from_map(track_map: dict[str, Any] | None, is_auto: bool) -> tuple[str, str, str, bool] | None:
        if not isinstance(track_map, dict) or not track_map:
            return None
        ordered_langs = [lang for lang in preferred_langs if lang in track_map]
        for lang in track_map:
            if lang not in ordered_langs and not lang.startswith("live_chat"):
                ordered_langs.append(lang)
        for lang in ordered_langs:
            tracks = track_map.get(lang)
            if not isinstance(tracks, list):
                continue
            for ext in preferred_exts:
                for track in tracks:
                    if isinstance(track, dict) and track.get("ext") == ext and track.get("url"):
                        return lang, ext, str(track["url"]), is_auto
        return None

    return _from_map(subtitles, False) or _from_map(auto_captions, True)


def _format_chapters_block(chapters: list[dict[str, Any]] | None) -> str:
    if not chapters:
        return ""
    lines: list[str] = []
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        sec = int(float(ch.get("start_time") or 0.0))
        title = str(ch.get("title") or "").strip()
        if not title:
            continue
        mins, rem = divmod(sec, 60)
        hrs, mins = divmod(mins, 60)
        ts = f"{hrs:02d}:{mins:02d}:{rem:02d}" if hrs else f"{mins:02d}:{rem:02d}"
        lines.append(f"{ts} {title}")
    return "\n".join(lines)


class YouTubeClient:
    """Zero-dependency YouTube metadata, search, subtitle, and heatmap client via portable yt-dlp."""

    def __init__(
        self,
        paths: Paths,
        audit: Callable[[str, str, bool, dict[str, Any]], None] | None = None,
    ):
        self.paths = paths
        self.audit = audit

    def _record_audit(self, session_id: str, purpose: str, detail: dict[str, Any]) -> None:
        if self.audit:
            self.audit(session_id, purpose, False, detail)

    @property
    def ytdlp_path(self) -> Path | None:
        candidate = self.paths.root / "bin" / executable_name("yt-dlp")
        if candidate.exists():
            return candidate
        found = shutil.which("yt-dlp")
        return Path(found) if found else None

    async def _run_ytdlp_json(self, args: list[str], *, timeout: float = 25.0) -> dict[str, Any]:
        exe = self.ytdlp_path
        if exe is None:
            raise YouTubeError(
                "ytdlp_missing",
                "Portable yt-dlp is required for YouTube support. Run `doctor --fix` to install it.",
            )
        cmd = [str(exe), "--no-warnings", "--dump-single-json", *args]
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        try:
            completed = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise YouTubeError("youtube_timeout", f"yt-dlp timed out after {timeout}s") from exc
        if completed.returncode != 0:
            err = (completed.stderr or completed.stdout or "").strip()[-400:]
            raise YouTubeError("youtube_fetch_failed", err or f"yt-dlp exited with code {completed.returncode}")
        raw = (completed.stdout or "").strip()
        if not raw:
            raise YouTubeError("youtube_empty_response", "yt-dlp returned empty JSON output")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise YouTubeError("youtube_invalid_json", f"Invalid JSON from yt-dlp: {exc}") from exc
        if not isinstance(data, dict):
            raise YouTubeError("youtube_invalid_json", "Expected JSON object from yt-dlp")
        return data

    async def resolve_id(self, source: str) -> str:
        yt_id = extract_youtube_id(source)
        if yt_id:
            return yt_id
        raise YouTubeError("invalid_youtube_source", f"Could not extract a YouTube video ID from: {source}")

    async def search_videos(
        self,
        query: str,
        session_id: str,
        *,
        page: int = 1,
        limit: int = 20,
        order: str | None = None,
    ) -> list[dict[str, Any]]:
        del page  # ytsearch returns top N results directly
        capped = max(1, min(int(limit), 25))
        prefix = "ytsearchdate" if order == "pubdate" else "ytsearch"
        payload = await self._run_ytdlp_json(
            ["--flat-playlist", "--skip-download", f"{prefix}{capped}:{query}"],
            timeout=25.0,
        )
        entries = payload.get("entries") or []
        results: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            yt_id = str(entry.get("id") or "").strip()
            if not _YT_ID_RE.match(yt_id):
                continue
            video_id = f"yt_{yt_id}"
            duration = int(float(entry.get("duration") or 0))
            views = int(entry.get("view_count") or 0)
            likes = int(entry.get("like_count") or 0)
            comments = int(entry.get("comment_count") or 0)
            pub_ts = entry.get("timestamp") or _parse_upload_date(entry.get("upload_date"))
            url = str(entry.get("webpage_url") or entry.get("url") or f"https://www.youtube.com/watch?v={yt_id}")
            if not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={yt_id}"
            categories = entry.get("categories") or []
            typename = str(categories[0]) if isinstance(categories, list) and categories else ""
            results.append(
                {
                    "platform": "youtube",
                    "video_id": video_id,
                    "bvid": video_id,
                    "external_id": yt_id,
                    "title": str(entry.get("title") or "").strip(),
                    "author": str(entry.get("channel") or entry.get("uploader") or "").strip(),
                    "typename": typename,
                    "duration_seconds": duration,
                    "play_count": views,
                    "favorites_count": 0,
                    "like_count": likes,
                    "comment_count": comments,
                    "published_at": pub_ts,
                    "description": str(entry.get("description") or "").strip(),
                    "url": url,
                }
            )
        self._record_audit(
            session_id,
            "youtube_search",
            {"query": query, "order": order or "relevance", "returned": len(results)},
        )
        return results

    async def metadata(
        self,
        yt_id: str,
        session_id: str,
        *,
        include_comments: bool = False,
    ) -> dict[str, Any]:
        url = f"https://www.youtube.com/watch?v={yt_id}"
        args = ["--skip-download", "--no-playlist"]
        if include_comments:
            args.extend(["--write-comments", "--extractor-args", "youtube:max_comments=20,20,0,0"])
        args.append(url)
        info = await self._run_ytdlp_json(args, timeout=30.0)
        description = str(info.get("description") or "").strip()
        chapters = info.get("chapters") or []
        chapters_text = _format_chapters_block(chapters)
        if chapters_text and chapters_text.splitlines()[0][:5] not in description:
            description = f"{description}\n\nChapters:\n{chapters_text}".strip()

        pub_ts = info.get("timestamp") or _parse_upload_date(info.get("upload_date"))
        categories = info.get("categories") or []
        typename = str(categories[0]) if isinstance(categories, list) and categories else ""
        video_id = f"yt_{yt_id}"
        raw_comments = info.get("comments") if include_comments else []
        video = {
            "id": video_id,
            "platform": "youtube",
            "bvid": video_id,
            "external_id": yt_id,
            "aid": None,
            "cid": None,
            "page": 1,
            "page_count": 1,
            "pages_summary": [],
            "title": str(info.get("title") or yt_id).strip(),
            "part_title": "",
            "description": description,
            "duration": int(float(info.get("duration") or 0)),
            "owner": str(info.get("channel") or info.get("uploader") or "").strip(),
            "typename": typename,
            "published_at": pub_ts,
            "url": str(info.get("webpage_url") or url),
            "copyright": 1,
            "stat": {
                "view": int(info.get("view_count") or 0),
                "like": int(info.get("like_count") or 0),
                "coin": 0,
                "favorite": 0,
                "reply": int(info.get("comment_count") or 0),
            },
            "chapters": chapters if isinstance(chapters, list) else [],
            "heatmap": info.get("heatmap") if isinstance(info.get("heatmap"), list) else [],
            "_yt_subtitles": info.get("subtitles") or {},
            "_yt_auto_captions": info.get("automatic_captions") or {},
            "_yt_comments": raw_comments if isinstance(raw_comments, list) else [],
        }
        self._record_audit(
            session_id,
            "youtube_metadata",
            {"yt_id": yt_id, "duration": video["duration"], "chapters": len(video["chapters"])},
        )
        return video

    async def transcript(self, video: dict[str, Any], session_id: str) -> dict[str, Any]:
        picked = _pick_subtitle_track(video.get("_yt_subtitles"), video.get("_yt_auto_captions"))
        if not picked:
            return {
                "status": "no_public_subtitle",
                "segments": [],
                "language": None,
                "credential_used": False,
                "credential_may_help": False,
            }
        lang, ext, track_url, is_auto = picked
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(track_url, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
            if ext == "json3":
                segments = parse_json3_subtitles(resp.json())
            else:
                segments = parse_vtt_subtitles(resp.text)
            self._record_audit(
                session_id,
                "youtube_subtitle",
                {"lang": lang, "ext": ext, "is_auto": is_auto, "segments": len(segments)},
            )
            if not segments:
                return {
                    "status": "no_public_subtitle",
                    "segments": [],
                    "language": lang,
                    "credential_used": False,
                    "credential_may_help": False,
                }
            return {
                "status": "auto_subtitle" if is_auto else "public_subtitle",
                "segments": segments,
                "language": lang,
                "credential_used": False,
                "credential_may_help": False,
            }
        except Exception as exc:
            return {
                "status": "subtitle_fetch_failed",
                "segments": [],
                "language": lang,
                "error": str(exc),
                "credential_used": False,
                "credential_may_help": False,
            }

    async def comments(self, video: dict[str, Any], session_id: str) -> dict[str, Any]:
        del session_id
        raw = video.get("_yt_comments") or []
        if not raw:
            return {
                "status": "skipped_in_quick_open",
                "comments": [],
                "message": "YouTube comments are skipped during quick open for speed; use depth='standard' if comment clues are needed.",
            }
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw[:30]):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            normalized.append(
                {
                    "comment_id": str(item.get("id") or f"yt_c_{idx}"),
                    "parent_id": None if item.get("parent") in (None, "root") else str(item.get("parent")),
                    "like_count": int(item.get("like_count") or 0),
                    "is_pinned": 1 if item.get("is_pinned") else 0,
                    "is_up": 1 if item.get("author_is_uploader") else 0,
                    "created_at": item.get("timestamp"),
                    "text": text,
                    "reply_count": 0,
                }
            )
        return {
            "status": "available" if normalized else "empty",
            "comments": normalized,
            "message": f"Fetched {len(normalized)} YouTube comments.",
        }
