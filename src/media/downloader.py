from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any

from ..bilibili.credentials import CredentialError


def _classify_ytdlp_auth_error(stderr: str) -> str | None:
    lower = (stderr or "").lower()
    if any(k in lower for k in ("401", "login required", "sessdata", "not logged in", "cookie expired")):
        return "credential_expired"
    if any(k in lower for k in ("403", "charge", "upower", "vip", "member", "paid", "entitlement")):
        return "entitlement_required"
    if any(k in lower for k in ("412", "429", "-352", "-412", "rate limit")):
        return "credential_cooldown"
    return None



class MediaDownloaderMixin:
    def _active_media_scope(self, *, audio_only: bool) -> str | None:
        creds = self.credentials
        if creds is None or not creds.has_cookie():
            return None
        if self.private_media:
            if not creds.scope_enabled("member_media"):
                return None
            health = creds.health(scope="member_media")
            return None if (health.get("expired") or health.get("cooldown_active")) else "member_media"
        if not audio_only and creds.scope_enabled("media_hd"):
            health = creds.health(scope="media_hd")
            return None if (health.get("expired") or health.get("cooldown_active")) else "media_hd"
        return None

    def _record_ytdlp_auth_failure(self, scope: str, stderr: str) -> str:
        reason = _classify_ytdlp_auth_error(stderr) or "auth_download_failed"
        if self.credentials is not None:
            if reason == "credential_expired":
                self.credentials.mark_expired()
            elif reason == "credential_cooldown":
                self.credentials.mark_cooldown(1800, scope=scope)
        return reason

    @property
    def ffmpeg_path(self) -> Path | None:
        candidate = self.paths.root / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if candidate.exists():
            return candidate
        found = shutil.which("ffmpeg")
        return Path(found) if found else None

    @property
    def ytdlp_path(self) -> Path | None:
        candidate = self.paths.root / "bin" / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
        if candidate.exists():
            return candidate
        found = shutil.which("yt-dlp")
        return Path(found) if found else None

    @property
    def direct_media_available(self) -> bool:
        return self.ffmpeg_path is not None and self.ytdlp_path is not None

    async def _exec_bytes(self, command: list[str], timeout: int = 300) -> tuple[int, bytes, str]:
        env = self.paths.environment(self.session_id)
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": self.session_dir,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Own process group: timeout/cancellation must include ffmpeg/yt-dlp children.
            kwargs["start_new_session"] = True
        process = await asyncio.create_subprocess_exec(*command, **kwargs)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            _terminate_tree(process)
            try:
                await asyncio.wait_for(process.communicate(), timeout=15)
            except TimeoutError:
                pass
            raise TimeoutError(f"Command exceeded {timeout}s: {command[0]}") from None
        except asyncio.CancelledError:
            _terminate_tree(process)
            try:
                await asyncio.wait_for(process.communicate(), timeout=15)
            except TimeoutError:
                pass
            raise
        return (
            process.returncode or 0,
            stdout,
            stderr.decode("utf-8", errors="replace"),
        )

    async def _exec(self, command: list[str], timeout: int = 300) -> tuple[int, str, str]:
        rc, stdout_bytes, stderr = await self._exec_bytes(command, timeout=timeout)
        return rc, stdout_bytes.decode("utf-8", errors="replace"), stderr

    def _media_cache_path(self, url: str, audio_only: bool) -> Path:
        digest = hashlib.sha256(url.encode()).hexdigest()[:16]
        ext = "m4a" if audio_only else "mp4"
        return self.media_dir / f"{digest}.{ext}"

    def _find_existing_video(self, url: str) -> Path | None:
        direct = self._media_cache_path(url, audio_only=False)
        if direct.exists() and direct.stat().st_size > 0:
            return direct
        return None

    def _auth_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {"credential_used": bool(self._last_download_auth.get("authenticated"))}
        if self._last_download_auth.get("fallback_reason"):
            meta["credential_fallback_reason"] = self._last_download_auth["fallback_reason"]
        return meta

    async def _run_ytdlp_with_auth(
        self,
        url: str,
        target: Path,
        *,
        audio_only: bool,
        section: str | None,
        timeout: int,
        raise_on_failure: bool,
    ) -> Path | None:
        ytdlp = self.ytdlp_path
        ffmpeg = self.ffmpeg_path
        if not ytdlp or not ffmpeg:
            if raise_on_failure:
                raise RuntimeError("Portable yt-dlp or ffmpeg is not installed.")
            return None

        template = str(target.with_suffix("")) + ".%(ext)s"
        scope = self._active_media_scope(audio_only=audio_only)

        def _build_cmd(use_hd: bool, cookie_file: Path | None) -> list[str]:
            if audio_only:
                fmt = "bestaudio[ext=m4a]/bestaudio/best"
            elif use_hd:
                fmt = "bv*[height<=1080][ext=mp4]/bv*[height<=1080]/b[height<=1080]/b"
            else:
                fmt = "bv*[height<=720][ext=mp4]/bv*[height<=720]/b[height<=720]/b"
            cmd = [
                str(ytdlp),
                "--no-playlist",
                "--no-warnings",
                "--quiet",
                "--ffmpeg-location",
                str(ffmpeg.parent),
            ]
            if section:
                cmd.extend(["--download-sections", section])
            cmd.extend(["-f", fmt])
            if cookie_file is not None:
                cmd.extend(["--cookies", str(cookie_file)])
            if not audio_only:
                cmd.extend(["--merge-output-format", "mp4"])
            cmd.extend(["-o", template, url])
            return cmd

        def _locate_downloaded() -> Path | None:
            if target.exists() and target.stat().st_size > 0:
                return target
            for match in sorted(
                self.media_dir.glob(f"{target.stem}.*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                if match.stat().st_size > 0:
                    return match
            return None

        self._last_download_auth = {"authenticated": False, "scope": None, "fallback_reason": None}
        if scope and self.credentials is not None:
            try:
                with self.credentials.netscape_cookie_file(self.session_dir / "tmp", scope) as cookie_path:
                    rc, _, err = await self._exec(
                        _build_cmd(use_hd=not audio_only, cookie_file=cookie_path), timeout=timeout
                    )
                found = _locate_downloaded() if rc == 0 else None
                if found is not None:
                    self._last_download_auth = {"authenticated": True, "scope": scope, "fallback_reason": None}
                    return found
                reason = self._record_ytdlp_auth_failure(scope, err)
                self._last_download_auth = {"authenticated": False, "scope": scope, "fallback_reason": reason}
                if self.private_media:
                    if raise_on_failure:
                        raise RuntimeError(reason)
                    return None
            except CredentialError as error:
                self._last_download_auth = {"authenticated": False, "scope": scope, "fallback_reason": str(error)}
                if self.private_media:
                    if raise_on_failure:
                        raise RuntimeError(str(error)) from error
                    return None
            except Exception:
                if self.private_media:
                    if raise_on_failure:
                        raise
                    return None

        if self.private_media:
            reason = str(self._last_download_auth.get("fallback_reason") or "entitlement_required")
            self._last_download_auth["fallback_reason"] = reason
            if raise_on_failure:
                raise RuntimeError(reason)
            return None

        try:
            rc, _, err = await self._exec(_build_cmd(use_hd=False, cookie_file=None), timeout=timeout)
            if rc == 0:
                found = _locate_downloaded()
                if found is not None:
                    return found
                if raise_on_failure:
                    raise RuntimeError(f"Downloaded media not found for {url}")
            elif raise_on_failure:
                raise RuntimeError(f"yt-dlp failed ({rc}): {err[-600:]}")
        except Exception:
            if raise_on_failure:
                raise
        return None

    async def _download_section(
        self,
        url: str,
        start: float,
        end: float,
        *,
        audio_only: bool = False,
        timeout: int = 120,
    ) -> Path | None:
        """Download only the requested [start, end] clip via yt-dlp --download-sections."""
        if not self.ytdlp_path or not self.ffmpeg_path:
            return None
        scope = self._active_media_scope(audio_only=audio_only)
        mode_tag = "a" if audio_only else ("vhd" if scope else "v")
        ext = ".m4a" if audio_only else ".mp4"
        digest = hashlib.sha256(f"{url}:{mode_tag}:{int(start)}-{int(end)}".encode()).hexdigest()[:16]
        target = self.media_dir / f"clip-{digest}{ext}"
        if target.exists() and target.stat().st_size > 0:
            self._last_download_auth = {"authenticated": bool(scope), "scope": scope, "fallback_reason": None}
            return target
        section = f"*{_format_time(start)}-{_format_time(end)}"
        return await self._run_ytdlp_with_auth(
            url,
            target,
            audio_only=audio_only,
            section=section,
            timeout=timeout,
            raise_on_failure=False,
        )

    async def _ensure_media(self, url: str, audio_only: bool, timeout: int = 180) -> Path:
        if not audio_only:
            existing_video = self._find_existing_video(url)
            if existing_video:
                return existing_video
        else:
            existing_audio = self._media_cache_path(url, audio_only=True)
            if existing_audio.exists() and existing_audio.stat().st_size > 0:
                return existing_audio
            existing_video = self._find_existing_video(url)
            if existing_video:
                return existing_video

        target = self._media_cache_path(url, audio_only=audio_only)
        found = await self._run_ytdlp_with_auth(
            url,
            target,
            audio_only=audio_only,
            section=None,
            timeout=timeout,
            raise_on_failure=True,
        )
        assert found is not None
        return found

    async def _acquire_media(
        self,
        url: str,
        *,
        start: float | None,
        end: float | None,
        audio_only: bool,
        video_duration: float,
        kind: str,
    ) -> tuple[Path | None, bool, dict[str, Any] | None]:
        """Acquire a cached full file, bounded clip, or full fallback with private/duration guardrails."""
        if audio_only:
            existing_audio = self._media_cache_path(url, audio_only=True)
            cached_full = existing_audio if (existing_audio.exists() and existing_audio.stat().st_size > 0) else self._find_existing_video(url)
        else:
            cached_full = self._find_existing_video(url)
        if cached_full is not None:
            return cached_full, False, None

        if start is not None and end is not None:
            clip = await self._download_section(url, start, end, audio_only=audio_only, timeout=120)
            if clip is not None:
                return clip, True, None
            if self.private_media:
                reason = self._last_download_auth.get("fallback_reason") or "entitlement_required"
                return None, False, {
                    "ok": False,
                    "error": reason,
                    "message": (
                        f"Authenticated member/charging {kind} download failed ({reason}); "
                        "enable scope 'member_media' with a valid entitled account."
                    ),
                    "kind": kind,
                    "window": [start, end],
                }
            if video_duration > 600:
                label = "audio section" if audio_only else "section"
                target_label = "full-audio" if audio_only else "full-video"
                return None, False, {
                    "ok": False,
                    "error": "clip_download_failed",
                    "message": (
                        f"Bounded {label} download failed for a {int(video_duration)}s video; "
                        f"refusing silent {target_label} fallback to protect bandwidth and disk."
                    ),
                    "kind": kind,
                    "window": [start, end],
                    "duration_seconds": int(video_duration),
                }

        media = await self._ensure_media(url, audio_only=audio_only, timeout=180)
        return media, False, None


def _terminate_tree(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # The leader may have exited or become a zombie after the returncode check.
            pass


def _format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
