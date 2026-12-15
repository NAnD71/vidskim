from __future__ import annotations

import asyncio
import re
import threading
import time
from pathlib import Path
from typing import Any

from ..bilibili.credentials import CredentialStore
from ..paths import Paths
from . import asr
from .downloader import MediaDownloaderMixin, _format_time
from .frames import gate_roi_rgb_stream, optimize_frames, parse_roi

_SHOWINFO_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


class WatchRunner(MediaDownloaderMixin):
    """Isolated local media runner: direct yt-dlp + ffmpeg + faster-whisper + RapidOCR."""

    def __init__(
        self,
        paths: Paths,
        session_id: str,
        *,
        credentials: CredentialStore | None = None,
        private_media: bool = False,
    ):
        self.paths = paths
        self.session_id = session_id
        self.credentials = credentials
        self.private_media = bool(private_media)
        self.session_dir = paths.ensure_session(session_id)
        # Private/member media is strictly isolated inside session_dir and never written to shared public_media.
        self.media_dir = (self.session_dir / "private_media") if self.private_media else paths.public_media
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._last_download_auth: dict[str, Any] = {"authenticated": False, "scope": None, "fallback_reason": None}

    async def read_window(
        self,
        url: str,
        start: float,
        end: float,
        max_frames: int,
        *,
        video_duration: float = 0.0,
        roi: str | None = None,
    ) -> dict[str, Any]:
        if end <= start:
            return {"error": "invalid_window", "message": "end must be greater than start"}
        if end - start > 300:
            return {
                "error": "window_too_large",
                "message": "A visual window is limited to 300 seconds; split the request by evidence need.",
            }
        try:
            roi_box = parse_roi(roi)
        except ValueError as error:
            return {"ok": False, "error": "invalid_roi", "message": str(error), "kind": "visual"}
        started = time.time()
        if not self.direct_media_available:
            return {
                "error": "media_tools_unavailable",
                "message": "Portable ffmpeg and yt-dlp are required for targeted visual reads.",
            }
        try:
            media, is_clip, acquire_err = await self._acquire_media(
                url,
                start=start,
                end=end,
                audio_only=False,
                video_duration=video_duration,
                kind="visual",
            )
            if acquire_err is not None or media is None:
                return acquire_err or {"ok": False, "error": "clip_download_failed", "kind": "visual"}

            sample_count = max(1, min(max_frames + 3, 12))
            span = max(end - start, 1.0)
            frame_dir = self.session_dir / "artifacts" / f"vis-{int(started * 1000)}"
            frame_dir.mkdir(parents=True, exist_ok=True)
            ffmpeg = str(self.ffmpeg_path)
            crop_prefix = ""
            if roi_box is not None:
                rx, ry, rw, rh = roi_box
                crop_prefix = f"crop=iw*{rw:.4f}:ih*{rh:.4f}:iw*{rx:.4f}:ih*{ry:.4f},"

            scene_pattern = frame_dir / "scene_%02d.jpg"
            scene_cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-y"]
            if not is_clip:
                scene_cmd.extend(["-ss", str(start)])
            scene_cmd.extend(["-i", str(media), "-t", str(round(span, 2))])
            scene_cmd.extend(
                [
                    "-vf",
                    f"{crop_prefix}select='gt(scene,0.28)',showinfo",
                    "-fps_mode",
                    "vfr",
                    "-frames:v",
                    str(sample_count),
                    "-q:v",
                    "4",
                    str(scene_pattern),
                ]
            )
            rc_scene, _, stderr_scene = await self._exec(scene_cmd, timeout=60)
            scene_files = sorted(
                p for p in frame_dir.glob("scene_*.jpg") if p.stat().st_size > 0
            ) if rc_scene == 0 else []

            pts_matches = [float(m) for m in _SHOWINFO_PTS_RE.findall(stderr_scene or "")]
            timed_extracted: list[tuple[float, int, Path]] = []
            for idx, path in enumerate(scene_files, start=1):
                rel_ts = pts_matches[idx - 1] if idx - 1 < len(pts_matches) else span * idx / (len(scene_files) + 1)
                abs_ts = start + rel_ts
                target_name = frame_dir / f"scene_{idx:02d}_{int(abs_ts)}s.jpg"
                try:
                    path.rename(target_name)
                    timed_extracted.append((abs_ts, 0, target_name))
                except OSError:
                    timed_extracted.append((abs_ts, 0, path))

            has_scene = bool(timed_extracted)
            sampling_strategy = "scene_change"

            if len(timed_extracted) < max_frames:
                uniform_count = sample_count if not timed_extracted else max(max_frames - len(timed_extracted) + 1, 2)
                fps_rate = round(max(0.05, min(2.0, uniform_count / span)), 4)
                uniform_pattern = frame_dir / "uniform_%02d.jpg"
                uniform_cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
                if not is_clip:
                    uniform_cmd.extend(["-ss", str(start)])
                uniform_cmd.extend(
                    [
                        "-i",
                        str(media),
                        "-t",
                        str(round(span, 2)),
                        "-vf",
                        f"{crop_prefix}fps={fps_rate}",
                        "-frames:v",
                        str(uniform_count),
                        "-q:v",
                        "4",
                        str(uniform_pattern),
                    ]
                )
                rc_uni, _, _ = await self._exec(uniform_cmd, timeout=60)
                uniform_files = sorted(
                    p for p in frame_dir.glob("uniform_*.jpg") if p.stat().st_size > 0
                ) if rc_uni == 0 else []
                for idx, path in enumerate(uniform_files, start=1):
                    rel_ts = span * (idx - 0.5) / max(len(uniform_files), 1)
                    abs_ts = start + rel_ts
                    target_name = frame_dir / f"frame_{idx:02d}_{int(abs_ts)}s.jpg"
                    try:
                        path.rename(target_name)
                        timed_extracted.append((abs_ts, 1, target_name))
                    except OSError:
                        timed_extracted.append((abs_ts, 1, path))
                sampling_strategy = "scene_plus_uniform" if has_scene else "uniform"

            timed_extracted.sort(key=lambda item: (item[0], item[1], str(item[2])))
            extracted = [item[2] for item in timed_extracted]

            optimized = optimize_frames(
                extracted,
                output_dir=frame_dir,
                max_frames=max_frames,
                make_contact_sheet=True,
            )
            asr.preload_ocr()
            ocr_lines = await asyncio.to_thread(asr.try_local_ocr, optimized["frames"])
            payload: dict[str, Any] = {
                "ok": bool(optimized["frames"]),
                "error": None if optimized["frames"] else "no_frames_extracted",
                "kind": "visual",
                "window": [start, end],
                "section_download": is_clip,
                "sampling_strategy": sampling_strategy,
                "max_frames": max_frames,
                "frames": optimized["frames"],
                "frames_dropped_duplicates": optimized["dropped_duplicates"],
                "contact_sheet": optimized["contact_sheet"],
                "contact_sheet_grid": optimized.get("contact_sheet_grid"),
                "contact_sheet_frames": optimized.get("contact_sheet_frames", 0),
                "dedup_method": optimized["dedup_method"],
                "ocr": ocr_lines,
                "report": "\n".join(ocr_lines)[:8000] if ocr_lines else "",
                "elapsed_seconds": round(time.time() - started, 2),
                **self._auth_meta(),
            }
            if roi_box is not None:
                payload["roi"] = list(roi_box)
            return payload
        except TimeoutError as error:
            return {"ok": False, "error": "visual_timeout", "message": str(error), "kind": "visual"}
        except Exception as error:
            return {"ok": False, "error": "visual_failed", "message": str(error), "kind": "visual"}

    async def scan_hard_subtitles(
        self,
        url: str,
        start: float,
        end: float,
        *,
        video_duration: float = 0.0,
        sample_fps: float = 0.5,
        roi_bottom_ratio: float = 0.25,
    ) -> dict[str, Any]:
        """Low-cost bottom-ROI change-gated RapidOCR scan for videos with burned-in subtitles."""
        if end <= start:
            return {"ok": False, "error": "invalid_window", "message": "end must be greater than start"}
        if end - start > 300:
            return {
                "ok": False,
                "error": "window_too_large",
                "message": "A subtitle_ocr window is limited to 300 seconds; scan by 5-minute chunks.",
            }
        started = time.time()
        if not self.direct_media_available:
            return {
                "ok": False,
                "error": "media_tools_unavailable",
                "message": "Portable ffmpeg and yt-dlp are required for hard-subtitle OCR scanning.",
            }
        try:
            media, is_clip, acquire_err = await self._acquire_media(
                url,
                start=start,
                end=end,
                audio_only=False,
                video_duration=video_duration,
                kind="subtitle_ocr",
            )
            if acquire_err is not None or media is None:
                return acquire_err or {"ok": False, "error": "clip_download_failed", "kind": "subtitle_ocr"}

            span = max(end - start, 1.0)
            ratio = max(0.15, min(roi_bottom_ratio, 0.45))
            y_offset = round(1.0 - ratio, 3)
            roi_w, roi_h = 640, 160
            cmd = [str(self.ffmpeg_path), "-nostdin", "-hide_banner", "-loglevel", "error"]
            if not is_clip:
                cmd.extend(["-ss", str(start)])
            cmd.extend(
                [
                    "-i",
                    str(media),
                    "-t",
                    str(round(span, 2)),
                    "-vf",
                    f"fps={sample_fps},crop=iw:ih*{ratio}:0:ih*{y_offset},scale={roi_w}:{roi_h}",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "pipe:1",
                ]
            )
            rc, raw_rgb, err = await self._exec_bytes(cmd, timeout=90)
            if rc != 0 or len(raw_rgb) < roi_w * roi_h * 3:
                return {
                    "ok": False,
                    "error": "roi_extract_failed",
                    "message": (err[-400:] if err else "No ROI frames piped for subtitle OCR."),
                    "kind": "subtitle_ocr",
                    "window": [start, end],
                }

            gated = gate_roi_rgb_stream(
                raw_rgb,
                width=roi_w,
                height=roi_h,
                start_seconds=start,
                sample_fps=sample_fps,
            )
            asr.preload_ocr()
            segments = await asyncio.to_thread(
                asr.ocr_roi_strips,
                gated["gated"],
                step_seconds=round(1.0 / max(sample_fps, 0.05), 2),
            )
            result: dict[str, Any] = {
                "ok": True,
                "error": None,
                "kind": "subtitle_ocr",
                "window": [start, end],
                "section_download": is_clip,
                "zero_disk_pipe": True,
                "frames_sampled": gated["sampled_count"],
                "frames_changed": gated.get("changed_count", len(gated["gated"])),
                "frames_ocr_executed": len(gated["gated"]),
                "frames_skipped_unchanged": gated["skipped_unchanged"],
                "downsampled": bool(gated.get("downsampled")),
                "covered_until": gated.get("covered_until", end),
                "gate_method": gated["gate_method"],
                "segments": segments,
                "segments_found": len(segments),
                "elapsed_seconds": round(time.time() - started, 2),
                **self._auth_meta(),
            }
            if result["downsampled"] and span > 180:
                result["hint"] = (
                    "Window was uniformly downsampled to cap OCR load; for >180s full-video speech without public subtitles, "
                    "prefer kind='transcribe' or optogram_process(depth='transcript')."
                )
            return result
        except TimeoutError as error:
            return {"ok": False, "error": "subtitle_ocr_timeout", "message": str(error), "kind": "subtitle_ocr"}
        except Exception as error:
            return {"ok": False, "error": "subtitle_ocr_failed", "message": str(error), "kind": "subtitle_ocr"}

    async def transcribe(
        self,
        url: str,
        start: float | None = None,
        end: float | None = None,
        initial_prompt: str | None = None,
        *,
        video_duration: float = 0.0,
    ) -> dict[str, Any]:
        started = time.time()
        if start is not None and end is not None and end <= start:
            return {"ok": False, "error": "invalid_window", "message": "end must be greater than start"}
        if not self.direct_media_available:
            return {
                "ok": False,
                "error": "media_tools_unavailable",
                "message": "Portable ffmpeg and yt-dlp are required for local transcription.",
            }
        cancel_event = threading.Event()
        wav_path: Path | None = None
        try:
            media, is_clip, acquire_err = await self._acquire_media(
                url,
                start=start,
                end=end,
                audio_only=True,
                video_duration=video_duration,
                kind="local_transcription",
            )
            if acquire_err is not None or media is None:
                return acquire_err or {"ok": False, "error": "clip_download_failed", "kind": "local_transcription"}
            wav_path = self.session_dir / "tmp" / f"asr-{int(started * 1000)}.wav"
            wav_path.parent.mkdir(parents=True, exist_ok=True)
            ffmpeg_cmd = [str(self.ffmpeg_path), "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            if not is_clip and start is not None:
                ffmpeg_cmd.extend(["-ss", str(start)])
            ffmpeg_cmd.extend(["-i", str(media)])
            if not is_clip and end is not None:
                duration = end - (start or 0.0)
                ffmpeg_cmd.extend(["-t", str(duration)])
            ffmpeg_cmd.extend(["-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path)])
            rc, _, err = await self._exec(ffmpeg_cmd, timeout=90)
            if rc != 0 or not wav_path.exists():
                return {
                    "ok": False,
                    "error": "audio_extract_failed",
                    "message": err[-500:] or "ffmpeg audio extraction failed",
                    "kind": "local_transcription",
                }

            model_spec = self._resolve_whisper_model_spec()
            offset = float(start or 0.0)
            asr.preload_whisper()
            transcript = await asyncio.to_thread(
                asr.transcribe_wav_local,
                wav_path,
                model_spec,
                offset,
                initial_prompt,
                cancel_event,
            )

            segments = transcript["segments"]
            if not segments:
                return {
                    "ok": False,
                    "error": "transcript_unavailable",
                    "transcript_status": "unavailable",
                    "kind": "local_transcription",
                    "segments": [],
                    "report": "",
                    "elapsed_seconds": round(time.time() - started, 2),
                    "cloud_tokens_required": 0,
                    "credential_used": False,
                }
            report_lines = [f"[{_format_time(s['from'])}] {s['content']}" for s in segments]
            full_report = "\n".join(report_lines)
            return {
                "ok": True,
                "error": None,
                "kind": "local_transcription",
                "transcript_status": "available",
                "language": transcript.get("language"),
                "device": transcript.get("device"),
                "model": transcript.get("model"),
                "window": [start, end] if (start is not None or end is not None) else None,
                "segment_count": len(segments),
                "segments": segments,
                "report": full_report[:16000],
                "report_truncated": len(full_report) > 16000,
                "elapsed_seconds": round(time.time() - started, 2),
                "cloud_tokens_required": 0,
                **self._auth_meta(),
            }
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        except TimeoutError as error:
            cancel_event.set()
            return {
                "ok": False,
                "error": "transcribe_timeout",
                "message": str(error),
                "kind": "local_transcription",
            }
        except Exception as error:
            msg = str(error)
            code = msg if msg in {"credential_expired", "credential_cooldown", "entitlement_required"} else "transcribe_failed"
            return {
                "ok": False,
                "error": code,
                "message": msg,
                "kind": "local_transcription",
            }
        finally:
            if wav_path is not None:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _resolve_whisper_model_spec(self) -> tuple[str, Path | None]:
        name = self.paths.default_whisper_model()
        hub = self.paths.models / "hf" / "hub"
        repo_dir = hub / f"models--Systran--faster-whisper-{name}"
        snapshots = sorted(repo_dir.glob("snapshots/*"))
        for snap in reversed(snapshots):
            if (snap / "model.bin").exists():
                return name, snap
        return name, None
