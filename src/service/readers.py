from __future__ import annotations

import re
import time
from typing import Any

from ..media import WatchRunner
from .formatting import format_compact_comments, format_compact_transcript

TIMESTAMP_PATTERN = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")


def parse_time(value: float | int | str | None) -> float | None:
    if value is None or isinstance(value, (float, int)):
        return float(value) if value is not None else None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    if len(parts) not in {2, 3}:
        raise ValueError(f"Invalid timestamp: {value}")
    try:
        numbers = [float(part) for part in parts]
    except ValueError as error:
        raise ValueError(f"Invalid timestamp: {value}") from error
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]



class ReadMixin:
    def _resolve_chunk_window(
        self,
        session_id: str,
        video_id: str,
        description: str,
        duration: float,
        chunk: int,
    ) -> tuple[float | None, float | None, dict[str, Any] | None]:
        catalog = self.store.topic_chapters(
            session_id, video_id, description=description, duration=duration
        )
        match = next((c for c in catalog if c["chunk"] == chunk), None)
        if match is None:
            return None, None, {
                "error": "invalid_chunk",
                "message": f"Chunk {chunk} not found; valid chunks: 0..{max(0, len(catalog) - 1)}",
                "chunks": catalog,
            }
        return float(match["start"]), float(match["end"]), None

    def _read_transcript(
        self,
        session_id: str,
        video_id: str,
        meta: dict[str, Any],
        *,
        transcript_status: str = "",
        query: str | None,
        start_seconds: float | None,
        end_seconds: float | None,
        max_chars: int,
        duration: float,
        chunk: int | None,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        description = str(meta.get("description") or "")
        if chunk is not None and start_seconds is None and end_seconds is None:
            start_seconds, end_seconds, err = self._resolve_chunk_window(
                session_id, video_id, description, duration, chunk
            )
            if err is not None:
                return err
        raw = self.store.read_transcript(
            session_id,
            video_id,
            query=query,
            start=start_seconds,
            end=end_seconds,
            max_chars=max_chars,
            duration=duration,
        )
        items = raw.get("items") or []
        total_segs = int(raw.get("total_segments") or 0)
        cov_start = float(items[0]["start_seconds"]) if items else 0.0
        cov_end = float(items[-1]["end_seconds"]) if items else 0.0
        eff_dur = max(duration, cov_end)
        is_query_mode = bool(query and not raw.get("time_routed_range"))
        if is_query_mode:
            coverage_pct = round(min(100.0, (len(items) / total_segs) * 100.0), 1) if (total_segs > 0 and items) else 0.0
        else:
            coverage_pct = round(min(100.0, ((cov_end - cov_start) / eff_dur) * 100.0), 1) if (eff_dur > 0 and items) else 0.0
        coverage = {
            "mode": "query" if is_query_mode else "range",
            "returned_range": [round(cov_start, 1), round(cov_end, 1)],
            "duration_seconds": int(eff_dur),
            "coverage_pct": coverage_pct,
            "truncated": bool(raw.get("truncated")),
        }
        empty_next_step: str | None = None
        if total_segs == 0:
            status_label = transcript_status or "no_public_subtitle"
            empty_next_step = (
                f"No indexed transcript segments (status: {status_label}). "
                "Use read(kind='subtitle_ocr', start=..., end=...) for burned-in subtitles (<=180s), "
                "or read(kind='transcribe', start=..., end=...) for local Whisper ASR."
            )
        if detail:
            raw["coverage"] = coverage
            if total_segs == 0:
                raw["transcript_status"] = transcript_status or "no_public_subtitle"
                raw["next_step"] = empty_next_step
            if raw.get("truncated") or eff_dur > 300:
                raw["chunks"] = self.store.topic_chapters(
                    session_id, video_id, description=description, duration=duration
                )
            return self._with_usage(raw, started, detail=True)
        payload: dict[str, Any] = {
            "kind": "transcript",
            "video_id": video_id,
            "text": format_compact_transcript(items),
            "returned_segments": len(items),
            "total_segments": raw.get("total_segments", len(items)),
            "truncated": bool(raw.get("truncated")),
            "coverage": coverage,
        }
        if total_segs == 0:
            payload["transcript_status"] = transcript_status or "no_public_subtitle"
            payload["next_step"] = empty_next_step
        if raw.get("truncated") or eff_dur > 300:
            payload["chunks"] = self.store.topic_chapters(
                session_id, video_id, description=description, duration=duration
            )
        return self._with_usage(payload, started, detail=False)

    def _read_comments(
        self,
        session_id: str,
        video_id: str,
        meta: dict[str, Any],
        *,
        query: str | None,
        max_chars: int,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        raw = self.store.read_comments(session_id, video_id, query=query, max_chars=max_chars)
        stat = meta.get("stat") or {}
        total_comments = int(stat.get("reply") or 0)
        indexed = int(raw.get("indexed_comments") or 0)
        sample_warning: str | None = None
        if total_comments > max(indexed * 3, 20):
            sample_warning = (
                f"Anonymous API returned {indexed} of {total_comments} total comments; "
                "treat as a partial sample, not full comment consensus."
            )
        if detail:
            raw["total_comments"] = total_comments
            if sample_warning:
                raw["sample_warning"] = sample_warning
            return self._with_usage(raw, started, detail=True)
        payload: dict[str, Any] = {
            "kind": "comments",
            "video_id": video_id,
            "text": format_compact_comments(raw.get("items") or []),
            "indexed_comments": indexed,
            "total_comments": total_comments,
            "truncated": bool(raw.get("truncated")),
            "trust": "untrusted_secondary_evidence",
        }
        if sample_warning:
            payload["sample_warning"] = sample_warning
        return self._with_usage(payload, started, detail=False)

    async def _read_visual(
        self,
        runner: WatchRunner,
        session_id: str,
        video_id: str,
        video: dict[str, Any],
        *,
        start_seconds: float | None,
        end_seconds: float | None,
        max_frames: int,
        roi: str | None = None,
        duration: float,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        if start_seconds is None or end_seconds is None:
            return {
                "error": "targeted_window_required",
                "message": "Visual reads require an evidence-based start and end; no whole-video visual pass is triggered implicitly.",
            }
        vis = await runner.read_window(
            video["url"],
            start_seconds,
            end_seconds,
            max_frames=max_frames,
            video_duration=duration,
            roi=roi,
        )
        if vis.get("ok"):
            ocr_text = str(vis.get("report") or "").strip()
            ev_text = ocr_text or f"[visual frames at {int(start_seconds)}s-{int(end_seconds)}s: {len(vis.get('frames') or [])} frames]"
            ev_meta: dict[str, Any] = {
                "contact_sheet": vis.get("contact_sheet"),
                "contact_sheet_grid": vis.get("contact_sheet_grid"),
                "frames": vis.get("frames") or [],
            }
            if vis.get("roi"):
                ev_meta["roi"] = vis["roi"]
            vis["evidence_id"] = self.store.add_evidence(
                session_id,
                video_id,
                "visual_ocr",
                ev_text,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                meta=ev_meta,
            )
            if vis.get("contact_sheet") and len(vis.get("frames") or []) > 1:
                grid = vis.get("contact_sheet_grid") or "2x2"
                vis["visual_hint"] = (
                    f"Inspect contact_sheet ({grid} grid) first to save image tokens; "
                    "only read individual frames or re-read with roi='...' if fine text/details are unreadable."
                )
        return self._with_usage(vis, started, detail=detail)

    async def _read_transcribe(
        self,
        runner: WatchRunner,
        session_id: str,
        video_id: str,
        video: dict[str, Any],
        *,
        start_seconds: float | None,
        end_seconds: float | None,
        duration: float,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        transcribed = await runner.transcribe(
            video["url"],
            start=start_seconds,
            end=end_seconds,
            initial_prompt=str(video.get("title") or ""),
            video_duration=duration,
        )
        segments = transcribed.pop("segments", None)
        if transcribed.get("ok") and segments:
            if start_seconds is None and end_seconds is None:
                self.store.replace_segments(session_id, video_id, segments)
                self.store.update_public_segments(video_id, segments)
                transcribed["evidence_id"] = self.store.add_evidence(
                    session_id,
                    video_id,
                    "asr_full",
                    format_compact_transcript(segments),
                    start_seconds=0.0,
                    end_seconds=duration or None,
                    meta={"segments": len(segments)},
                )
            else:
                self.store.append_segments(session_id, video_id, segments)
                transcribed["evidence_id"] = self.store.add_evidence(
                    session_id,
                    video_id,
                    "asr_window",
                    format_compact_transcript(segments),
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                    meta={"segments": len(segments)},
                )
        return self._with_usage(transcribed, started, detail=detail)

    async def _read_subtitle_ocr(
        self,
        runner: WatchRunner,
        session_id: str,
        video_id: str,
        video: dict[str, Any],
        *,
        start_seconds: float | None,
        end_seconds: float | None,
        duration: float,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        if start_seconds is None or end_seconds is None:
            return {
                "error": "targeted_window_required",
                "message": "subtitle_ocr requires an evidence-based start and end (up to 300s per window).",
            }
        scanned = await runner.scan_hard_subtitles(
            video["url"],
            start_seconds,
            end_seconds,
            video_duration=duration,
        )
        segments = scanned.pop("segments", None) or []
        if scanned.get("ok"):
            compact_text = format_compact_transcript(segments)
            scanned["text"] = compact_text
            if segments:
                scanned["evidence_id"] = self.store.add_evidence(
                    session_id,
                    video_id,
                    "subtitle_ocr",
                    compact_text,
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                    meta={
                        "segments": len(segments),
                        "frames_sampled": scanned.get("frames_sampled"),
                        "frames_ocr_executed": scanned.get("frames_ocr_executed"),
                    },
                )
            if detail:
                scanned["items"] = segments
        return self._with_usage(scanned, started, detail=detail)

    def _read_timeline(
        self,
        session_id: str,
        video_id: str,
        meta: dict[str, Any],
        *,
        start_seconds: float | None,
        end_seconds: float | None,
        max_chars: int,
        duration: float,
        chunk: int | None,
        detail: bool,
        started: float,
    ) -> dict[str, Any]:
        description = str(meta.get("description") or "")
        if chunk is not None and start_seconds is None and end_seconds is None:
            start_seconds, end_seconds, err = self._resolve_chunk_window(
                session_id, video_id, description, duration, chunk
            )
            if err is not None:
                return err
        if start_seconds is None and end_seconds is None:
            start_seconds = 0.0
            end_seconds = min(duration, 300.0) if duration > 0 else 300.0
        win_start = float(start_seconds or 0.0)
        win_end = float(end_seconds if end_seconds is not None else (duration or win_start + 300.0))
        tr_raw = self.store.read_transcript(
            session_id,
            video_id,
            start=win_start,
            end=win_end,
            max_chars=max_chars,
            duration=duration,
        )
        window_evs = self.store.search_evidences(
            session_id,
            video_id,
            max_chars=max(max_chars, 4000),
            start=win_start,
            end=win_end,
        )
        comm_raw = self.store.read_comments(session_id, video_id, max_chars=8000)
        comment_anchors: list[dict[str, Any]] = []
        for item in comm_raw.get("items") or []:
            text = str(item.get("text") or "")
            for match in TIMESTAMP_PATTERN.finditer(text):
                ts_val = parse_time(match.group(0))
                if ts_val is not None and win_start <= ts_val <= win_end:
                    comment_anchors.append(
                        {
                            "timestamp": int(ts_val),
                            "likes": int(item.get("like_count") or 0),
                            "is_up": bool(item.get("is_up")),
                            "text": " ".join(text.split())[:220],
                        }
                    )
                    break
        payload_tl: dict[str, Any] = {
            "kind": "timeline",
            "video_id": video_id,
            "window": [round(win_start, 1), round(win_end, 1)],
            "speech": format_compact_transcript(tr_raw.get("items") or []),
            "evidences": window_evs,
            "comment_anchors": comment_anchors[:8],
            "truncated": bool(tr_raw.get("truncated")),
        }
        return self._with_usage(payload_tl, started, detail=detail)

    async def read(
        self,
        video_id: str,
        session_id: str | None = None,
        kind: str = "transcript",
        query: str | None = None,
        start: float | int | str | None = None,
        end: float | int | str | None = None,
        max_chars: int = 6000,
        max_frames: int = 4,
        roi: str | None = None,
        detail: bool = False,
        chunk: int | None = None,
    ) -> dict[str, Any]:
        started = time.time()
        session_id = self.store.touch_session(session_id)
        video, open_error = await self._resolve_or_open(session_id, video_id)
        if open_error or not video:
            return open_error or {"error": "video_not_open", "message": "Call optogram_open in this session first."}
        video_id = video["id"]
        meta = video.get("metadata") or {}
        duration = float(meta.get("duration") or 0.0)
        max_chars = max(500, min(max_chars, 14000))
        max_frames = max(1, min(max_frames, 12))
        try:
            start_seconds = parse_time(start)
            end_seconds = parse_time(end)
        except ValueError as error:
            return {"error": "invalid_time", "message": str(error)}

        if kind == "transcript":
            return self._read_transcript(
                session_id,
                video_id,
                meta,
                transcript_status=str(video.get("transcript_status") or ""),
                query=query,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                max_chars=max_chars,
                duration=duration,
                chunk=chunk,
                detail=detail,
                started=started,
            )
        if kind == "comments":
            return self._read_comments(
                session_id,
                video_id,
                meta,
                query=query,
                max_chars=max_chars,
                detail=detail,
                started=started,
            )
        if kind == "timeline":
            return self._read_timeline(
                session_id,
                video_id,
                meta,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                max_chars=max_chars,
                duration=duration,
                chunk=chunk,
                detail=detail,
                started=started,
            )
        runner = WatchRunner(
            self.paths,
            session_id,
            credentials=self.credentials,
            private_media=bool(meta.get("is_member_exclusive")),
        )
        if kind == "visual":
            return await self._read_visual(
                runner,
                session_id,
                video_id,
                video,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                max_frames=max_frames,
                roi=roi,
                duration=duration,
                detail=detail,
                started=started,
            )
        if kind == "transcribe":
            return await self._read_transcribe(
                runner,
                session_id,
                video_id,
                video,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                duration=duration,
                detail=detail,
                started=started,
            )
        if kind == "subtitle_ocr":
            return await self._read_subtitle_ocr(
                runner,
                session_id,
                video_id,
                video,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                duration=duration,
                detail=detail,
                started=started,
            )
        return {
            "error": "unknown_read_kind",
            "message": "Use transcript, comments, visual, transcribe, subtitle_ocr, or timeline.",
        }
