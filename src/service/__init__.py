from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any

from ..bilibili import BiliClient, BiliError, CredentialStore, extract_bvid
from ..bilibili.credentials import secret_storage_name
from ..intelligence import planner, ranking, videoshot
from ..media import WatchRunner
from ..paths import Paths
from ..providers import YouTubeClient, YouTubeError, detect_platform, extract_youtube_id
from ..providers.youtube import extract_heatmap_spikes
from ..store import Store
from .formatting import format_compact_comments, format_compact_transcript, format_published_date
from .readers import TIMESTAMP_PATTERN, ReadMixin, parse_time
from .search import SearchMixin
from .usage import estimate_tokens, evidence_usage

__all__ = ["OptogramService", "TIMESTAMP_PATTERN", "WatchRunner", "parse_time"]


class OptogramService(ReadMixin, SearchMixin):
    def __init__(self, paths: Paths | None = None):
        self.paths = paths or Paths.resolve()
        self.store = Store(self.paths)
        self.credentials = CredentialStore(self.paths)
        self._qr_prompted = False
        self._qr_relogin_prompted = False

    async def maybe_qr_login_url(self) -> str | None:
        """Start a non-blocking QR login once on first run, and once again if a stored cookie expires."""
        if self.credentials.qr_prompt_disabled():
            return None
        has_cookie = self.credentials.has_cookie()
        if has_cookie:
            expired = bool(self.credentials.health().get("expired"))
            if not expired:
                self._qr_relogin_prompted = False
                return None
            if self._qr_relogin_prompted:
                return None
            self._qr_relogin_prompted = True
        else:
            if self._qr_prompted:
                return None
            self._qr_prompted = True
        from ..bilibili import start_qr_login_background

        return await asyncio.to_thread(start_qr_login_background, self.paths)

    def _client(self, session_id: str) -> BiliClient:
        return BiliClient(
            self.credentials,
            audit=lambda sid, purpose, used, detail: self.store.audit(
                sid, "fetch", purpose, used, detail
            ),
        )

    def _youtube_client(self, session_id: str) -> YouTubeClient:
        return YouTubeClient(
            self.paths,
            audit=lambda sid, purpose, used, detail: self.store.audit(
                sid, "fetch", purpose, used, detail
            ),
        )

    async def _open_youtube(
        self,
        source: str,
        *,
        session_id: str,
        goal: str,
        depth: str,
        started: float,
    ) -> dict[str, Any]:
        yt_client = self._youtube_client(session_id)
        public_cache_hit = False
        try:
            yt_id = await yt_client.resolve_id(source)
            video_id = f"yt_{yt_id}"
            cached = self.store.get_public_video(video_id)
            if cached and depth == "quick" and cached.get("transcript_status") != "subtitle_fetch_failed":
                video = cached["metadata"]
                transcript = {
                    "status": cached["transcript_status"],
                    "segments": cached["segments"],
                    "language": None,
                    "credential_used": False,
                    "credential_may_help": False,
                }
                public_cache_hit = True
            else:
                video = await yt_client.metadata(
                    yt_id,
                    session_id,
                    include_comments=(depth != "quick"),
                )
                transcript = await yt_client.transcript(video, session_id)
            already_has_comments = self.store.has_comments(session_id, video["id"])
            if already_has_comments:
                existing_comm = self.store.read_comments(session_id, video["id"], max_chars=200000)
                comments = {
                    "status": "available",
                    "comments": existing_comm.get("items") or [],
                    "message": "reused session-cached comments",
                }
            else:
                comments = await yt_client.comments(video, session_id)
        except YouTubeError as error:
            return {
                "error": error.code,
                "message": str(error),
                "platform": "youtube",
                "session_id": session_id,
            }

        # Strip large transient yt-dlp subtitle/comment payloads before persisting metadata
        persisted_video = {k: v for k, v in video.items() if not k.startswith("_yt_")}
        if not public_cache_hit and transcript["status"] != "subtitle_fetch_failed":
            self.store.save_public_video(
                persisted_video["id"], persisted_video, transcript["status"], transcript["segments"]
            )
        elif transcript["segments"]:
            self.store.update_public_segments(persisted_video["id"], transcript["segments"])
        if transcript["segments"]:
            self.store.replace_segments(session_id, persisted_video["id"], transcript["segments"])
        if not already_has_comments and comments["comments"]:
            self.store.replace_comments(session_id, persisted_video["id"], comments["comments"])
        self.store.save_video(session_id, persisted_video, transcript["status"])
        self.store.audit(
            session_id,
            "open",
            "video",
            False,
            {"platform": "youtube", "yt_id": yt_id, "depth": depth, "public_cache_hit": public_cache_hit},
        )

        if transcript["segments"]:
            next_step = "Read chapter-sized transcript evidence, assess coverage, and avoid frames unless visual evidence is needed."
        else:
            next_step = "Use read(kind='transcribe') for local Whisper, or targeted read(kind='visual') on key chapters/heatmap windows."

        stat = persisted_video.get("stat") or {}
        published_date = format_published_date(persisted_video.get("published_at"))
        metadata_payload: dict[str, Any] = {
            "title": persisted_video.get("title"),
            "description": persisted_video.get("description"),
            "duration": persisted_video.get("duration"),
            "owner": persisted_video.get("owner"),
            "platform": "youtube",
        }
        if published_date:
            metadata_payload["published"] = published_date
        if stat:
            metadata_payload["stats"] = {
                "view": int(stat.get("view") or 0),
                "like": int(stat.get("like") or 0),
                "reply": int(stat.get("reply") or 0),
            }
        result = {
            "session_id": session_id,
            "platform": "youtube",
            "video_id": persisted_video["id"],
            "external_id": yt_id,
            "url": persisted_video["url"],
            "title": persisted_video.get("title"),
            "author": persisted_video.get("owner"),
            "duration_seconds": int(persisted_video.get("duration") or 0),
            **({"published": published_date} if published_date else {}),
            "public_cache_hit": public_cache_hit,
            "goal": goal,
            "depth": depth,
            "metadata": metadata_payload,
            "transcript": {
                "status": transcript["status"],
                "segments": len(transcript["segments"]),
                "language": transcript.get("language"),
                "credential_may_help": False,
            },
            "comments": {
                "status": comments["status"],
                "stored": len(comments["comments"]),
                "total_comments": int(stat.get("reply") or 0),
                "credential_escalation_allowed": False,
                "message": comments.get("message", ""),
            },
            "transcript_preview": self.store.read_transcript(
                session_id, persisted_video["id"], max_chars=1400
            ),
            "comment_planning_preview": self._comment_planning_preview(
                session_id, persisted_video["id"]
            ),
            "next_step": next_step,
        }
        return self._with_usage(result, started)

    async def open(
        self,
        source: str,
        session_id: str | None = None,
        goal: str = "summary",
        depth: str = "quick",
        page: int = 1,
        allow_user_credential: bool = False,
        allow_auto_subtitle: bool = True,
        anonymous_only: bool = False,
    ) -> dict[str, Any]:
        started = time.time()
        session_id = self.store.touch_session(session_id)
        if detect_platform(source) == "youtube":
            return await self._open_youtube(
                source,
                session_id=session_id,
                goal=goal,
                depth=depth,
                started=started,
            )
        client = self._client(session_id)
        public_cache_hit = False
        if anonymous_only:
            allow_user_credential = False
            allow_meta_cred = False
            allow_sub_cred = False
            allow_comm_cred = False
        else:
            auto_subtitle = allow_auto_subtitle and self.credentials.auto_subtitle_enabled()
            allow_member = self.credentials.scope_enabled("member_media")
            allow_meta_cred = allow_user_credential or allow_member
            allow_sub_cred = allow_user_credential or auto_subtitle or allow_member
            allow_comm_cred = self.credentials.scope_enabled("comments")
        try:
            bvid = await client.resolve_bvid(source)
            cached = None if allow_user_credential else self.store.get_public_video(f"{bvid}_p{page}")
            if cached:
                video = cached["metadata"]
                if cached["segments"] or not allow_sub_cred:
                    transcript = {
                        "status": cached["transcript_status"],
                        "segments": cached["segments"],
                        "language": None,
                        "credential_used": False,
                        "credential_may_help": cached["transcript_status"] == "no_public_subtitle",
                    }
                    public_cache_hit = True
                else:
                    transcript = await client.transcript(
                        video, allow_credential=True, session_id=session_id
                    )
                    public_cache_hit = True
            else:
                video = await client.metadata(
                    bvid, page, allow_credential=allow_meta_cred, session_id=session_id
                )
                transcript = await client.transcript(
                    video, allow_credential=allow_sub_cred, session_id=session_id
                )
            already_has_comments = (
                not allow_user_credential
                and self.store.has_comments(session_id, video["id"])
            )
            if already_has_comments:
                existing_comm = self.store.read_comments(session_id, video["id"], max_chars=200000)
                comments = {
                    "status": "available",
                    "comments": existing_comm.get("items") or [],
                    "message": "reused session-cached comments",
                }
            else:
                comm_kwargs: dict[str, Any] = {}
                if "allow_credential" in inspect.signature(client.comments).parameters:
                    comm_kwargs["allow_credential"] = allow_comm_cred
                comments = await client.comments(video, session_id, **comm_kwargs)
        except BiliError as error:
            return {
                "error": error.code,
                "message": str(error),
                "session_id": session_id,
                "credential_policy": self._credential_policy(allow_user_credential),
            }
        used_cred = bool(video.get("metadata_credential_used") or transcript.get("credential_used"))
        transient_sub_status = transcript["status"] in {"credential_cooldown", "credential_expired"}
        is_member_exclusive = bool(video.get("is_member_exclusive"))
        # Private/member/charging videos MUST NEVER be written to the cross-session public cache.
        is_public_video = (
            not allow_user_credential
            and not video.get("metadata_credential_used")
            and not is_member_exclusive
        )
        if is_public_video and not transient_sub_status:
            if not public_cache_hit:
                self.store.save_public_video(
                    video["id"], video, transcript["status"], transcript["segments"]
                )
            elif transcript["segments"]:
                self.store.update_public_segments(video["id"], transcript["segments"])
        if transcript["segments"]:
            self.store.replace_segments(session_id, video["id"], transcript["segments"])
        if not already_has_comments:
            self.store.replace_comments(session_id, video["id"], comments["comments"])
        self.store.save_video(session_id, video, transcript["status"])
        self.store.audit(
            session_id,
            "open",
            "video",
            used_cred,
            {"bvid": bvid, "page": page, "depth": depth, "public_cache_hit": public_cache_hit},
        )
        if transcript["segments"]:
            next_step = "Read chapter-sized transcript evidence, assess coverage, and avoid frames unless visual evidence is needed."
        elif transcript.get("credential_may_help"):
            next_step = "Use local transcription, or reopen with allow_user_credential=true only after the user authorizes a core subtitle retry."
        else:
            next_step = "Use optogram_read kind=transcribe for local Whisper, then assess whether targeted frames are necessary."
        stat = video.get("stat") or {}
        views = int(stat.get("view") or 0)
        coins = int(stat.get("coin") or 0)
        likes = int(stat.get("like") or 0)
        pages_summary = video.get("pages_summary") or []
        suggested_page = ranking.suggest_page_for_goal(pages_summary, goal)
        metadata_payload = {
            key: video.get(key)
            for key in (
                "title",
                "part_title",
                "description",
                "duration",
                "owner",
                "page",
                "page_count",
                "copyright",
            )
        }
        published_date = format_published_date(video.get("published_at"))
        if published_date:
            metadata_payload["published"] = published_date
        if stat:
            metadata_payload["stats"] = {
                "view": views,
                "like": likes,
                "coin": coins,
                "favorite": int(stat.get("favorite") or 0),
                "coin_rate": round(coins / max(views, 1), 4),
                "coin_like_ratio": round(coins / max(likes, 1), 3),
            }
        if len(pages_summary) > 1:
            metadata_payload["pages_summary"] = pages_summary
            if suggested_page and suggested_page.get("page") != page:
                metadata_payload["suggested_page"] = suggested_page
        total_comments = int(stat.get("reply") or 0)
        result = {
            "session_id": session_id,
            "video_id": video["id"],
            "bvid": bvid,
            "url": video["url"],
            "title": video.get("title"),
            "author": video.get("owner"),
            "duration_seconds": int(video.get("duration") or 0),
            **({"published": published_date} if published_date else {}),
            "public_cache_hit": public_cache_hit,
            "goal": goal,
            "depth": depth,
            "metadata": metadata_payload,
            "transcript": {
                "status": transcript["status"],
                "segments": len(transcript["segments"]),
                "language": transcript.get("language"),
                "credential_may_help": transcript.get("credential_may_help", False),
            },
            "comments": {
                "status": comments["status"],
                "stored": len(comments["comments"]),
                "total_comments": total_comments,
                "credential_escalation_allowed": False,
                "message": comments.get("message", ""),
            },
            "transcript_preview": self.store.read_transcript(
                session_id, video["id"], max_chars=1400
            ),
            "comment_planning_preview": self._comment_planning_preview(
                session_id, video["id"]
            ),
            "credential_events": self.store.credential_events(session_id),
            "next_step": next_step,
        }
        return self._with_usage(result, started)

    @staticmethod
    def _credential_policy(allowed: bool) -> dict[str, Any]:
        return {
            "anonymous_first": True,
            "user_credential_allowed_for_core": allowed,
            "user_credential_allowed_for_comments": False,
            "credential_storage": f"{secret_storage_name()}; plaintext is never returned by tools",
        }

    def _comment_planning_preview(self, session_id: str, video_id: str) -> dict[str, Any]:
        evidence = self.store.read_comments(session_id, video_id, max_chars=2200)
        timestamps: list[str] = []
        for item in evidence["items"]:
            for match in TIMESTAMP_PATTERN.finditer(item["text"]):
                value = match.group(0)
                if value not in timestamps:
                    timestamps.append(value)
        clue_info = ranking.extract_comment_clues(evidence["items"], max_clues=3)
        evidence["priority_clues"] = clue_info["clues"]
        evidence["candidate_timestamps"] = timestamps[:20]
        return evidence

    @staticmethod
    def _with_usage(result: dict[str, Any], started: float, *, detail: bool = False) -> dict[str, Any]:
        if detail:
            result["token_usage"] = evidence_usage(result, started_at=started)
        else:
            result["evidence_tokens_est"] = estimate_tokens(result)
        return result

    def _lookup_video(self, session_id: str, video_id: str) -> dict[str, Any] | None:
        video = self.store.get_video(session_id, video_id)
        if video:
            return video
        bvid = extract_bvid(video_id)
        if bvid and video_id == bvid:
            return self.store.get_video(session_id, f"{bvid}_p1")
        yt_id = extract_youtube_id(video_id)
        if yt_id:
            return self.store.get_video(session_id, f"yt_{yt_id}")
        return None

    async def _resolve_or_open(
        self, session_id: str, video_id: str, goal: str = "summary"
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        video = self._lookup_video(session_id, video_id)
        if video:
            status = video.get("transcript_status")
            health = self.credentials.health()
            is_yt = (video.get("metadata") or {}).get("platform") == "youtube"
            should_retry = (
                status == "subtitle_fetch_failed"
                or (
                    (not is_yt)
                    and (
                        (status == "credential_cooldown" and not health.get("cooldown_active"))
                        or (status == "credential_expired" and not health.get("expired"))
                    )
                )
            )
            if not should_retry:
                return video, None
            reopened = await self.open(
                video["metadata"]["url"],
                session_id=session_id,
                goal=goal,
                depth="quick",
                page=int(video.get("page") or (video.get("metadata") or {}).get("page") or 1),
            )
            if not reopened.get("error"):
                return self.store.get_video(session_id, reopened["video_id"]), None
            return video, None
        looks_like_source = detect_platform(video_id) is not None
        if not looks_like_source:
            return None, {
                "error": "video_not_open",
                "message": "Pass a Bilibili (BV/b23/URL) or YouTube (youtube.com/youtu.be/yt:<id>) source, or call open first.",
            }
        opened = await self.open(video_id, session_id=session_id, goal=goal, depth="quick")
        if opened.get("error"):
            return None, opened
        return self.store.get_video(session_id, opened["video_id"]), None

    async def plan(
        self,
        video_id: str,
        goal: str = "summary",
        session_id: str | None = None,
        max_candidates: int = 6,
        include_danmaku: bool = True,
        detail: bool = False,
    ) -> dict[str, Any]:
        started = time.time()
        session_id = self.store.touch_session(session_id)
        video, open_error = await self._resolve_or_open(session_id, video_id, goal=goal)
        if open_error or not video:
            return open_error or {"error": "video_not_open", "message": "Call optogram_open in this session first."}
        video_id = video["id"]
        max_candidates = max(1, min(max_candidates, 12))
        transcript = self.store.read_transcript(session_id, video_id, max_chars=200000)
        comments = self.store.read_comments(session_id, video_id, max_chars=12000)
        segments = transcript.get("items") or []
        comment_items = comments.get("items") or []
        meta = video.get("metadata") or {}
        duration = float(meta.get("duration") or 0.0)
        description = str(meta.get("description") or "")

        danmaku_status = "skipped"
        danmaku_items: list[dict[str, Any]] = []
        videoshot_summary: dict[str, Any] | None = None
        heatmap_spikes: list[dict[str, Any]] = []
        is_youtube = meta.get("platform") == "youtube"
        should_probe_aux = not segments or duration >= 300
        if is_youtube:
            heatmap_spikes = extract_heatmap_spikes(meta.get("heatmap"), duration=duration)
            danmaku_status = "not_applicable_youtube"
        elif should_probe_aux:
            client = self._client(session_id)

            async def _fetch_dm() -> dict[str, Any]:
                if not include_danmaku:
                    return {"status": "skipped", "items": []}
                try:
                    return await asyncio.wait_for(client.danmaku(video, session_id), timeout=15)
                except Exception:
                    return {"status": "unavailable", "items": []}

            async def _fetch_vs() -> dict[str, Any] | None:
                if not hasattr(client, "videoshot"):
                    return None
                try:
                    raw_vs = await asyncio.wait_for(client.videoshot(video, session_id), timeout=12)
                except Exception:
                    return None
                if raw_vs.get("status") != "available" or not raw_vs.get("sprites"):
                    return None
                return await asyncio.to_thread(
                    videoshot.analyze_videoshot_sprites,
                    raw_vs["sprites"],
                    timestamps=raw_vs.get("index"),
                    img_x_len=int(raw_vs.get("img_x_len") or 10),
                    img_y_len=int(raw_vs.get("img_y_len") or 10),
                    img_x_size=int(raw_vs.get("img_x_size") or 160),
                    img_y_size=int(raw_vs.get("img_y_size") or 90),
                    duration=duration,
                )

            dm, videoshot_summary = await asyncio.gather(_fetch_dm(), _fetch_vs())
            danmaku_status = dm.get("status", "unavailable")
            danmaku_items = dm.get("items") or []

        plan_data = planner.build_evidence_plan(
            segments=segments,
            comments=comment_items,
            description=description,
            goal=goal,
            duration=duration,
            danmaku_items=danmaku_items,
            max_candidates=max_candidates,
            title=str(meta.get("title") or ""),
            typename=str(meta.get("typename") or ""),
            videoshot_summary=videoshot_summary,
            heatmap_spikes=heatmap_spikes,
        )
        danmaku_payload: dict[str, Any] = {"status": danmaku_status, "count": len(danmaku_items)}
        if detail:
            danmaku_payload["credential_used"] = False
        result = {
            "video_id": video_id,
            "bvid": video.get("bvid"),
            "goal": goal,
            "duration_seconds": int(duration),
            "danmaku": danmaku_payload,
            **plan_data,
        }
        if duration > 300 and segments:
            vs_times = [
                float(t["timestamp"])
                for t in ((videoshot_summary or {}).get("transitions") or [])
                if t.get("timestamp") is not None
            ]
            result["chunks"] = self.store.topic_chapters(
                session_id,
                video_id,
                description=description,
                duration=duration,
                transition_times=vs_times,
            )
        return self._with_usage(result, started, detail=detail)

    def assess(
        self,
        video_id: str,
        assessment: dict[str, Any],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        session_id = self.store.touch_session(session_id)
        video = self._lookup_video(session_id, video_id)
        if not video:
            return {"error": "video_not_open", "message": "Call optogram_open first."}
        video_id = video["id"]
        normalized = {
            "sufficient": bool(assessment.get("sufficient", False)),
            "covered": list(assessment.get("covered") or []),
            "gaps": list(assessment.get("gaps") or []),
            "next_cheapest_action": assessment.get("next_cheapest_action", "finish"),
            "reason": str(assessment.get("reason", ""))[:2000],
        }
        allowed = {
            "finish",
            "transcript",
            "comments",
            "visual",
            "transcribe",
            "stop_insufficient",
        }
        if normalized["next_cheapest_action"] not in allowed:
            return {"error": "invalid_next_action", "allowed": sorted(allowed)}
        if normalized["sufficient"] and normalized["gaps"]:
            normalized["sufficient"] = False
            normalized["reason"] += " | sufficient was downgraded because gaps remain"
        self.store.add_assessment(session_id, video_id, normalized)
        return {
            "saved": True,
            "assessment": normalized,
            "policy": {
                "comments_are_secondary_evidence": True,
                "whole_summary_requires_chapter_coverage": True,
                "visual_claims_require_visual_evidence_or_a_caveat": True,
                "budget_exhaustion_must_be_reported": True,
            },
        }

    def finish(
        self,
        video_id: str,
        summary: str,
        session_id: str | None = None,
        goal: str = "summary",
        comment_review: str = "",
    ) -> dict[str, Any]:
        session_id = self.store.touch_session(session_id)
        video = self._lookup_video(session_id, video_id)
        if not video:
            return {"error": "video_not_open", "message": "Call optogram_open first."}
        video_id = video["id"]
        self.store.finish(session_id, video_id, goal, summary[:60000], comment_review[:16000])
        return {
            "saved": True,
            "video_id": video_id,
            "followup": "Use optogram_ask with this session_id and video_id; cached evidence is read before new media.",
        }

    def ask(
        self,
        video_id: str,
        question: str,
        session_id: str | None = None,
        max_chars: int = 6000,
        detail: bool = False,
    ) -> dict[str, Any]:
        started = time.time()
        session_id = self.store.touch_session(session_id)
        video = self._lookup_video(session_id, video_id)
        if not video:
            return {"error": "video_not_open", "message": "Call optogram_open first."}
        video_id = video["id"]
        duration = float((video.get("metadata") or {}).get("duration") or 0.0)
        transcript = self.store.read_transcript(
            session_id, video_id, query=question, max_chars=max_chars, duration=duration
        )
        comments = self.store.read_comments(
            session_id, video_id, query=question, max_chars=min(max_chars, 2500)
        )
        evidences = self.store.search_evidences(
            session_id, video_id, query=question, max_chars=min(max_chars, 2500)
        )
        summary = self.store.latest_summary(session_id, video_id)
        tr_items = transcript.get("items") or []
        opening_excerpt = ""
        if not summary:
            covers_opening = bool(tr_items) and float(tr_items[0].get("start_seconds") or 0.0) <= 60.0
            if not covers_opening:
                opening_budget = min(1600, max(600, max_chars // 3))
                opening_raw = self.store.read_transcript(
                    session_id, video_id, start=0.0, max_chars=opening_budget, duration=duration
                )
                opening_excerpt = format_compact_transcript(opening_raw.get("items") or [])
        if detail:
            result: dict[str, Any] = {
                "video_id": video_id,
                "question": question,
                "cached_summary": summary,
                "transcript_matches": transcript,
                "evidence_matches": evidences,
                "comment_matches": comments,
                "next_step": "Assess these cached materials first. If inadequate, call optogram_read on the remaining time window or chunk.",
            }
            if opening_excerpt:
                result["opening_context"] = opening_excerpt
            return self._with_usage(result, started, detail=True)
        result = {
            "video_id": video_id,
            "question": question,
            "transcript_matches": format_compact_transcript(tr_items),
            "comment_matches": format_compact_comments(comments.get("items") or []),
            "next_step": "Assess these cached materials first. If inadequate, call optogram_read on the remaining time window or chunk.",
        }
        if opening_excerpt:
            result["opening_context"] = opening_excerpt
        if summary:
            result["cached_summary"] = summary
        if evidences:
            result["evidence_matches"] = evidences
        return self._with_usage(result, started, detail=False)
