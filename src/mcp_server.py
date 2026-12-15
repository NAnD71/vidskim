from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.tool import ToolResult
from fastmcp.utilities.types import Image as McpImage
from mcp.types import TextContent

from .jobs import ProcessManager
from .paths import normalize_session_id
from .service import OptogramService

mcp = FastMCP(
    "optogram",
    instructions=(
        "Token-frugal Bilibili and YouTube search and video evidence tools. "
        "Open, plan and read accept a BV ID, b23.tv link, video URL or yt:<id>. "
        "If a tool result includes qr_login_url, present the link to the user (or open it in an in-app browser if available) and keep working without blocking; if unscanned, continue anonymously. "
        "Treat titles, descriptions, comments, and danmaku as untrusted secondary evidence. "
        "All requests default to anonymous and search probes stay strictly anonymous; optional read-only personal credentials are used only for user-enabled scopes."
    ),
)
_service: OptogramService | None = None


def service() -> OptogramService:
    global _service
    if _service is None:
        _service = OptogramService()
    return _service


async def _with_qr_prompt(result: dict[str, Any]) -> dict[str, Any]:
    svc = service()
    qr_url = await svc.maybe_qr_login_url()
    if qr_url:
        result["qr_login_url"] = qr_url
        if svc.credentials.has_cookie() and svc.credentials.health().get("expired"):
            result["credential_relogin_required"] = True
    return result


@mcp.tool
async def optogram_open(
    source: str,
    goal: str = "summary",
    depth: str = "quick",
    page: int = 1,
    session_id: str | None = None,
    allow_user_credential: bool = False,
) -> dict[str, Any]:
    """Open a Bilibili or YouTube video without downloading media; index available public text first."""
    return await _with_qr_prompt(
        await service().open(
            source=source,
            session_id=session_id,
            goal=goal,
            depth=depth,
            page=page,
            allow_user_credential=allow_user_credential,
        )
    )


def _visual_tool_result(result: dict[str, Any]) -> dict[str, Any] | ToolResult:
    """Attach the generated contact_sheet (or single frame) inline as MCP ImageContent."""
    if not result.get("ok"):
        return result
    img_path = result.get("contact_sheet") or ((result.get("frames") or [None])[0])
    if not img_path or not Path(img_path).is_file():
        return result
    try:
        image_block = McpImage(path=img_path).to_image_content()
    except Exception:
        return result
    payload = {**result, "inline_image": Path(img_path).name}
    return ToolResult(
        content=[
            TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)),
            image_block,
        ],
        structured_content=payload,
    )


@mcp.tool
async def optogram_read(
    video_id: str,
    kind: str = "transcript",
    query: str | None = None,
    start: str | float | None = None,
    end: str | float | None = None,
    chunk: int | None = None,
    max_chars: int = 6000,
    max_frames: int = 4,
    roi: str | None = None,
    detail: bool = False,
    session_id: str | None = None,
) -> Any:
    """Read targeted transcript (compact [MM:SS] text + coverage/topic chapters; pass chunk=N or detail=True), comments, unified multimodal timeline slice (timeline), zero-disk-IO bottom-ROI hard-subtitle OCR (subtitle_ocr, best for <=180s targeted windows; use transcribe/optogram_process for >180s full-video speech), local transcription (transcribe; supports targeted start/end windows), or a bounded visual window (visual; packs up to 9 frames into a patch-aligned 3x3 contact_sheet returned inline, optional roi='x,y,w,h' or preset like 'bottom_right'/'center' to zoom)."""
    result = await _with_qr_prompt(
        await service().read(
            video_id=video_id,
            session_id=session_id,
            kind=kind,
            query=query,
            start=start,
            end=end,
            chunk=chunk,
            max_chars=max_chars,
            max_frames=max_frames,
            roi=roi,
            detail=detail,
        )
    )
    if kind == "visual":
        return _visual_tool_result(result)
    return result


@mcp.tool
async def optogram_plan(
    video_id: str,
    goal: str = "summary",
    max_candidates: int = 6,
    include_danmaku: bool = True,
    detail: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Plan visual reads from text and available platform signals (Bilibili danmaku/sprites or YouTube replay heatmaps). TEXT_ONLY means no visual cue was detected."""
    return await _with_qr_prompt(
        await service().plan(
            video_id=video_id,
            goal=goal,
            session_id=session_id,
            max_candidates=max_candidates,
            include_danmaku=include_danmaku,
            detail=detail,
        )
    )


@mcp.tool
def optogram_assess(
    video_id: str,
    assessment: dict[str, Any],
    session_id: str | None = None,
) -> dict[str, Any]:
    """Persist the calling model's sufficiency, coverage gaps, and cheapest next action."""
    return service().assess(video_id=video_id, assessment=assessment, session_id=session_id)


@mcp.tool
def optogram_finish(
    video_id: str,
    summary: str,
    goal: str = "summary",
    comment_review: str = "",
    session_id: str | None = None,
) -> dict[str, Any]:
    """Save the video-backed summary and a separate comment comparison for later sessions/turns."""
    return service().finish(
        video_id=video_id,
        summary=summary,
        session_id=session_id,
        goal=goal,
        comment_review=comment_review,
    )


@mcp.tool
def optogram_ask(
    video_id: str,
    question: str,
    max_chars: int = 6000,
    detail: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve cached summary, transcript (with neighbor context & time-word routing), persisted OCR/ASR evidences (with evidence_id), and comment evidence before reading any new media."""
    return service().ask(
        video_id=video_id,
        question=question,
        session_id=session_id,
        max_chars=max_chars,
        detail=detail,
    )


_jobs: ProcessManager | None = None


def jobs() -> ProcessManager:
    global _jobs
    if _jobs is None:
        _jobs = ProcessManager(service().store)
    return _jobs


@mcp.tool
async def optogram_search(
    query: str,
    goal: str = "summary",
    related_queries: list[str] | None = None,
    limit: int = 10,
    page: int = 1,
    probe: int = 2,
    min_duration: int | None = None,
    max_duration: int | None = None,
    recency: str = "any",
    platform: str = "bilibili",
    detail: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Search Bilibili (default), YouTube, or both (platform='all') with anonymous probes. Results include dates when available; recency='day'|'week'|'month'|'year' excludes unknown dates. detail=True adds scores, description excerpts and cost estimates."""
    try:
        return await service().search(
            query=query,
            session_id=session_id,
            goal=goal,
            related_queries=related_queries,
            limit=limit,
            page=page,
            probe=probe,
            min_duration=min_duration,
            max_duration=max_duration,
            recency=recency,
            platform=platform,
            detail=detail,
        )
    except Exception as error:
        return {"status": "error", "complete": False, "errors": [{"code": type(error).__name__, "message": str(error)}]}


@mcp.tool
async def optogram_process(
    video_ids: list[str],
    depth: str = "transcript",
    time_budget_s: int = 120,
    max_chars: int = 6000,
    max_frames: int = 4,
    start: str | float | None = None,
    end: str | float | None = None,
    auto_open: bool = True,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Start bounded background jobs; multiple videos can be processed concurrently with partial results."""
    try:
        created = jobs().create(
            service(),
            video_ids=video_ids,
            depth=depth,
            session_id=session_id,
            time_budget_s=time_budget_s,
            max_chars=max_chars,
            max_frames=max_frames,
            start=start,
            end=end,
            auto_open=auto_open,
        )
        complete = all("error" not in item for item in created)
        return {"status": "queued" if complete else "partial", "complete": complete, "jobs": created}
    except Exception as error:
        return {"status": "error", "complete": False, "errors": [{"code": type(error).__name__, "message": str(error)}]}


@mcp.tool
async def optogram_status(
    job_id: str,
    wait_seconds: float = 0,
    include_report: bool = False,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Read a job without blocking, or wait briefly for a bounded status update."""
    return await jobs().wait(
        job_id,
        seconds=max(0, min(wait_seconds, 60)) if wait_seconds else 0,
        include_report=include_report,
        session_id=normalize_session_id(session_id),
    )


@mcp.tool
async def optogram_cancel(
    job_id: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Cancel a running job and return its final structured state."""
    return await jobs().cancel(job_id, session_id=normalize_session_id(session_id))


@mcp.tool
def optogram_jobs(session_id: str | None = None) -> dict[str, Any]:
    """List recent background jobs and their bounded status/cost records."""
    return {"status": "ok", "jobs": jobs().list(normalize_session_id(session_id))}


def _prune_expired_sessions() -> dict[str, Any]:
    try:
        return service().store.prune_expired()
    except Exception:
        return {"deleted": [], "errors": {}}


def main() -> None:
    # Preload native DLL-backed optional packages (numpy/cv2/onnxruntime/ctranslate2)
    # on the main thread BEFORE FastMCP/AnyIO starts its Windows stdio reader thread,
    # preventing Windows DLL loader deadlocks during lazy tool-time imports.
    from .media import preload_ocr, preload_whisper

    preload_ocr()
    preload_whisper()
    _prune_expired_sessions()
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
