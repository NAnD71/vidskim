from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from .paths import normalize_session_id
from .service import OptogramService
from .service.usage import estimate_depth_cost, evidence_usage
from .store import Store

DEPTH_LIMITS = {"metadata": 4, "comments": 4, "transcript": 2, "visual": 1}
FINISHED = {"succeeded", "failed", "timeout", "cancelled", "interrupted"}


class ProcessManager:
    def __init__(self, store: Store):
        self.store = store
        self.tasks: dict[str, asyncio.Task] = {}
        self.semaphores = {depth: asyncio.Semaphore(limit) for depth, limit in DEPTH_LIMITS.items()}

    def create(
        self,
        service: OptogramService,
        video_ids: list[str],
        depth: str,
        session_id: str | None,
        time_budget_s: int = 120,
        max_chars: int = 6000,
        max_frames: int = 4,
        start: str | float | None = None,
        end: str | float | None = None,
        auto_open: bool = True,
    ) -> list[dict[str, Any]]:
        if depth not in DEPTH_LIMITS:
            return [{"error": "invalid_depth", "allowed": sorted(DEPTH_LIMITS)}]
        session_id = self.store.touch_session(session_id)
        time_budget_s = max(5, min(time_budget_s, 3600))
        created = []
        for video_id in video_ids:
            job_id = f"job_{uuid.uuid4().hex[:16]}"
            if not auto_open and not self.store.get_video(session_id, video_id):
                created.append(
                    {
                        "job_id": job_id,
                        "video_id": video_id,
                        "status": "failed",
                        "complete": False,
                        "errors": [{"code": "video_not_open", "message": "Call optogram_open first or enable auto_open"}],
                    }
                )
                continue
            now = time.time()
            payload = {
                "job_id": job_id,
                "session_id": session_id,
                "video_id": video_id,
                "depth": depth,
                "status": "queued",
                "complete": False,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "time_budget_s": time_budget_s,
                "auto_open": auto_open,
                "estimated_cost": estimate_depth_cost(depth),
                "token_usage": evidence_usage({"status": "queued"}, started_at=now),
                "result": None,
                "warnings": [],
                "errors": [],
            }
            self.store.create_job(job_id, session_id, video_id, depth, payload)
            task = asyncio.create_task(
                self._run_job(
                    job_id,
                    service,
                    video_id,
                    depth,
                    session_id,
                    time_budget_s,
                    max_chars,
                    max_frames,
                    start,
                    end,
                    auto_open,
                )
            )
            self.tasks[job_id] = task
            created.append(self._public(payload, include_report=True)
            )
        return created

    async def _run_job(
        self,
        job_id: str,
        service: OptogramService,
        video_id: str,
        depth: str,
        session_id: str,
        time_budget_s: int,
        max_chars: int,
        max_frames: int,
        start: str | float | None,
        end: str | float | None,
        auto_open: bool,
    ) -> None:
        semaphore = self.semaphores[depth]
        await semaphore.acquire()
        started = time.time()
        self._update(job_id, "running", {"started_at": started})
        try:
            current_video_id = video_id
            if auto_open and not self.store.get_video(session_id, current_video_id):
                opened = await service.open(source=video_id, session_id=session_id)
                if opened.get("error"):
                    self._update(
                        job_id,
                        "failed",
                        {
                            "complete": False,
                            "errors": [opened],
                            "finished_at": time.time(),
                        },
                    )
                    return
                current_video_id = opened["video_id"]
                self._update(job_id, "running", {"opened_video_id": current_video_id})
            if depth == "metadata":
                result = {
                    "kind": "metadata",
                    "metadata": self.store.get_video(session_id, current_video_id),
                }
            elif depth == "transcript":
                from .service import parse_time

                start_s = parse_time(start)
                end_s = parse_time(end)
                video_rec = self.store.get_video(session_id, current_video_id) or {}
                meta = video_rec.get("metadata") or {}
                duration = float(meta.get("duration") or 0.0)
                cached = self.store.read_transcript(
                    session_id,
                    current_video_id,
                    start=start_s,
                    end=end_s,
                    max_chars=max_chars,
                    duration=duration,
                )
                covered_end = self.store.max_segment_end(session_id, current_video_id)
                is_long_unbounded = start_s is None and end_s is None and duration > 600
                if cached["total_segments"] and (not is_long_unbounded or covered_end >= duration - 30.0):
                    result = cached
                elif is_long_unbounded:
                    chunk_s = 300.0
                    cursor = covered_end if covered_end >= 60.0 else 0.0
                    total_chunks = max(1, int((duration + chunk_s - 1) // chunk_s))
                    done_chunks = int(cursor // chunk_s)
                    deadline = time.time() + time_budget_s
                    last_chunk_res: dict[str, Any] = {}
                    while cursor < duration:
                        remaining = deadline - time.time()
                        if remaining <= 1.0:
                            raise TimeoutError(f"Exceeded {time_budget_s}s after {done_chunks}/{total_chunks} chunks")
                        c_end = min(duration, cursor + chunk_s)
                        last_chunk_res = await asyncio.wait_for(
                            service.read(
                                video_id=current_video_id,
                                session_id=session_id,
                                kind="transcribe",
                                start=cursor,
                                end=c_end,
                                max_chars=max_chars,
                                max_frames=max_frames,
                            ),
                            timeout=remaining,
                        )
                        if last_chunk_res.get("error") or last_chunk_res.get("ok") is False:
                            break
                        cursor = c_end
                        done_chunks += 1
                        self._update(
                            job_id,
                            "running",
                            {
                                "progress": {
                                    "chunks_done": done_chunks,
                                    "chunks_total": total_chunks,
                                    "covered_seconds": int(cursor),
                                    "duration_seconds": int(duration),
                                    "coverage_pct": round(min(100.0, (cursor / duration) * 100.0), 1),
                                    "resumable": cursor < duration,
                                }
                            },
                        )
                    if last_chunk_res.get("error") or last_chunk_res.get("ok") is False:
                        result = last_chunk_res
                    else:
                        result = {
                            "ok": True,
                            "kind": "chunked_transcription",
                            "chunks_done": done_chunks,
                            "chunks_total": total_chunks,
                            "covered_seconds": int(cursor),
                            "duration_seconds": int(duration),
                            "coverage_pct": round(min(100.0, (cursor / duration) * 100.0), 1),
                        }
                else:
                    result = await asyncio.wait_for(
                        service.read(
                            video_id=current_video_id,
                            session_id=session_id,
                            kind="transcribe",
                            start=start,
                            end=end,
                            max_chars=max_chars,
                            max_frames=max_frames,
                        ),
                        timeout=time_budget_s,
                    )
            else:
                result = await asyncio.wait_for(
                    service.read(
                        video_id=current_video_id,
                        session_id=session_id,
                        kind=depth,
                        start=start,
                        end=end,
                        max_chars=max_chars,
                        max_frames=max_frames,
                    ),
                    timeout=time_budget_s,
                )
            failed = bool(result.get("error") or result.get("ok") is False)
            self._update(
                job_id,
                "failed" if failed else "succeeded",
                {
                    "complete": not failed,
                    "result": result,
                    "errors": [result] if failed else [],
                    "finished_at": time.time(),
                },
            )
        except TimeoutError:
            self._update(
                job_id,
                "timeout",
                {
                    "complete": False,
                    "errors": [{"code": "timeout", "message": f"Exceeded {time_budget_s}s"}],
                    "finished_at": time.time(),
                },
            )
        except asyncio.CancelledError:
            self._update(
                job_id,
                "cancelled",
                {"complete": False, "finished_at": time.time()},
            )
        except Exception as error:
            self._update(
                job_id,
                "failed",
                {
                    "complete": False,
                    "errors": [{"code": type(error).__name__, "message": str(error)}],
                    "finished_at": time.time(),
                },
            )
        finally:
            semaphore.release()

    def _update(self, job_id: str, status: str, changes: dict[str, Any]) -> None:
        job = self.store.get_job(job_id)
        if not job:
            return
        payload = {**job["payload"], **changes, "status": status}
        evidence = payload.get("result") or {"status": status}
        frames = evidence.get("frames") if isinstance(evidence, dict) else []
        payload["token_usage"] = evidence_usage(
            evidence,
            started_at=payload.get("created_at") or time.time(),
            frames_sent=len(frames) if isinstance(frames, list) else 0,
        )
        self.store.update_job(job_id, status, payload)

    def _public(self, payload: dict[str, Any], include_report: bool) -> dict[str, Any]:
        result = dict(payload)
        if not include_report:
            result.pop("result", None)
        return result

    def _owned_job(self, job_id: str, session_id: str | None) -> dict[str, Any] | None:
        job = self.store.get_job(job_id)
        if not job:
            return None
        if session_id is not None and job["session_id"] != normalize_session_id(session_id):
            return None
        return job

    def get(
        self, job_id: str, include_report: bool = False, session_id: str | None = None
    ) -> dict[str, Any]:
        job = self._owned_job(job_id, session_id)
        if not job:
            return {"job_id": job_id, "status": "not_found", "complete": False, "errors": [{"code": "job_not_found"}]}
        payload = job["payload"]
        if payload.get("status") in {"queued", "running"} and job_id not in self.tasks:
            self._update(
                job_id,
                "interrupted",
                {
                    "complete": False,
                    "finished_at": time.time(),
                    "warnings": ["Server restarted before the job completed; cached evidence is preserved."],
                },
            )
            payload = self.store.get_job(job_id)["payload"]
        return self._public(payload, include_report)

    async def wait(
        self,
        job_id: str,
        seconds: float = 0,
        include_report: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not self._owned_job(job_id, session_id):
            return {"job_id": job_id, "status": "not_found", "complete": False, "errors": [{"code": "job_not_found"}]}
        task = self.tasks.get(job_id)
        if task and seconds > 0:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=seconds)
            except TimeoutError:
                pass
        return self.get(job_id, include_report=include_report, session_id=session_id)

    async def cancel(self, job_id: str, session_id: str | None = None) -> dict[str, Any]:
        job = self._owned_job(job_id, session_id)
        if not job:
            return {"job_id": job_id, "status": "not_found", "complete": False, "errors": [{"code": "job_not_found"}]}
        task = self.tasks.get(job_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        job = self._owned_job(job_id, session_id)
        if not job:
            return {"job_id": job_id, "status": "not_found", "complete": False, "errors": [{"code": "job_not_found"}]}
        if job["payload"].get("status") not in FINISHED:
            self._update(job_id, "cancelled", {"complete": False, "finished_at": time.time()})
        return self.get(job_id, include_report=True, session_id=session_id)

    def list(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return [self._public(job["payload"], include_report=False) for job in self.store.list_jobs(session_id)]
