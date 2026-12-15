"""Zero-download multimodal evidence planner (`optogram_plan`).

Fuses four cheap signals before downloading any video stream:
- Transcript visual-necessity classification (`REQUIRED` / `VERIFY` / `TEXT_ONLY`) over
  10s neighbor-merged windows, merged across <=15s gaps (capped at 90s).
- Anonymous danmaku Z-score burst peaks (`signals.detect_danmaku_spikes`).
- Zero-download SlowFast videoshot sprite transitions (`videoshot.analyze_videoshot_sprites`).
- Description chapter and comment timestamp anchors gated by lexical relevance to `goal`.
"""

from __future__ import annotations

from typing import Any

from .ranking import TIMESTAMP_PATTERN, lexical_relevance
from .signals import (
    _parse_mmss,
    classify_window_text,
    detect_danmaku_spikes,
    detect_visual_density,
    goal_mode,
    normalize_text,
)


def _extract_anchor_timestamps(
    comments: list[dict[str, Any]],
    description: str,
    duration: float,
) -> tuple[list[tuple[float, str]], list[tuple[float, str]]]:
    comment_anchors: list[tuple[float, str]] = []
    for item in comments:
        text = str(item.get("text") or "")
        for match in TIMESTAMP_PATTERN.finditer(text):
            sec = _parse_mmss(match.group(0))
            if sec is not None and (duration <= 0 or sec <= duration):
                comment_anchors.append((sec, text[:120]))

    chapter_anchors: list[tuple[float, str]] = []
    for line in (description or "").splitlines():
        match = TIMESTAMP_PATTERN.search(line)
        if match:
            sec = _parse_mmss(match.group(0))
            if sec is not None and (duration <= 0 or sec <= duration):
                chapter_anchors.append((sec, line.strip()[:120]))
    return comment_anchors, chapter_anchors


def _candidates_from_transcript(
    segments: list[dict[str, Any]],
    comment_anchors: list[tuple[float, str]],
    goal: str,
    duration: float,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        start_s = float(seg.get("start_seconds") or 0.0)
        end_s = float(seg.get("end_seconds") or start_s + 5.0)
        prev_text = ""
        if idx > 0:
            prev_end = float(segments[idx - 1].get("end_seconds") or 0.0)
            if start_s - prev_end <= 10.0:
                prev_text = str(segments[idx - 1].get("text") or "")
        curr_text = str(seg.get("text") or "")
        next_text = ""
        if idx + 1 < len(segments):
            next_start = float(segments[idx + 1].get("start_seconds") or 0.0)
            if next_start - end_s <= 10.0:
                next_text = str(segments[idx + 1].get("text") or "")
        window_text = " ".join(part for part in (prev_text, curr_text, next_text) if part)
        has_anchor = any(abs(sec - start_s) <= 20 for sec, _ in comment_anchors)
        verdict = classify_window_text(window_text, goal=goal, has_comment_anchor=has_anchor)
        if verdict["visual_need"] == "TEXT_ONLY":
            continue
        win_start = max(0, int(start_s) - 5)
        win_end = int(end_s) + 10
        if duration > 0:
            win_end = min(int(duration), win_end)
        candidates.append(
            {
                "start": win_start,
                "end": max(win_start + 5, win_end),
                "visual_need": verdict["visual_need"],
                "score": verdict["score"],
                "source": "transcript",
                "reason": verdict["reason"],
                "expected_evidence": verdict["expected_evidence"],
                "trigger_excerpt": normalize_text(curr_text)[:140],
                "read_plan": {
                    "transcript_first": False,
                    "max_frames": 2 if verdict["visual_need"] == "VERIFY" else 4,
                    "ocr_first": True,
                    "contact_sheet": True,
                },
            }
        )
    return candidates


def _merge_nearby_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for cand in sorted(candidates, key=lambda c: c["start"]):
        if merged and cand["start"] <= merged[-1]["end"] + 15 and (cand["end"] - merged[-1]["start"]) <= 90:
            prev = merged[-1]
            prev["end"] = max(prev["end"], cand["end"])
            if cand["visual_need"] == "REQUIRED":
                prev["visual_need"] = "REQUIRED"
                prev["read_plan"]["max_frames"] = 4
            if cand["score"] > prev["score"]:
                prev["score"] = cand["score"]
                prev["reason"] = cand["reason"]
                prev["trigger_excerpt"] = cand["trigger_excerpt"]
            for ev in cand["expected_evidence"]:
                if ev not in prev["expected_evidence"]:
                    prev["expected_evidence"].append(ev)
        else:
            merged.append(cand)
    return merged


def _append_auxiliary_candidates(
    merged: list[dict[str, Any]],
    *,
    spikes: list[dict[str, Any]],
    heatmap_spikes: list[dict[str, Any]],
    vs_transitions: list[dict[str, Any]],
    chapter_anchors: list[tuple[float, str]],
    comment_anchors: list[tuple[float, str]],
    has_segments: bool,
    goal: str,
    duration: float,
    max_candidates: int,
) -> None:
    def _overlaps(start_s: float, end_s: float) -> bool:
        return any(start_s <= existing["end"] + 10 and end_s >= existing["start"] - 10 for existing in merged)

    for spike in spikes:
        if _overlaps(spike["start"], spike["end"]):
            continue
        merged.append(
            {
                "start": spike["start"],
                "end": spike["end"],
                "visual_need": "VERIFY",
                "score": spike["score"],
                "source": "danmaku_spike",
                "reason": f"Danmaku spike ({spike['danmaku_count']} msgs, {spike['signal_hits']} signal hits).",
                "expected_evidence": ["highlighted moment", "key screen/claim"],
                "trigger_excerpt": " | ".join(spike["sample_danmaku"][:2]),
                "read_plan": {
                    "transcript_first": not has_segments,
                    "max_frames": 2,
                    "ocr_first": True,
                    "contact_sheet": True,
                },
            }
        )

    for hspike in heatmap_spikes:
        if _overlaps(hspike["start"], hspike["end"]):
            continue
        merged.append(
            {
                "start": int(hspike["start"]),
                "end": int(hspike["end"]),
                "visual_need": "VERIFY",
                "score": float(hspike.get("score") or 0.8),
                "source": "heatmap_spike",
                "reason": f"YouTube Most Replayed peak (intensity={hspike.get('intensity', 0):.2f}).",
                "expected_evidence": ["most-replayed segment", "key screen/claim"],
                "trigger_excerpt": f"heatmap peak @{int(hspike['start'])}s",
                "read_plan": {
                    "transcript_first": not has_segments,
                    "max_frames": 2,
                    "ocr_first": True,
                    "contact_sheet": True,
                },
            }
        )

    if vs_transitions and (not has_segments or len(merged) < max_candidates):
        for trans in vs_transitions:
            if _overlaps(trans["start"], trans["end"]):
                continue
            merged.append(
                {
                    "start": int(trans["start"]),
                    "end": int(trans["end"]),
                    "visual_need": "VERIFY",
                    "score": float(trans.get("score") or 2.8),
                    "source": "videoshot_transition",
                    "reason": (
                        f"Zero-download videoshot sprite detected major visual transition "
                        f"(change={trans.get('change_score', 0):.2f}) at {int(trans['timestamp'])}s."
                    ),
                    "expected_evidence": ["scene/slide transition", "on-screen state"],
                    "trigger_excerpt": f"sprite transition @{int(trans['timestamp'])}s",
                    "read_plan": {
                        "transcript_first": not has_segments,
                        "max_frames": 2,
                        "ocr_first": True,
                        "contact_sheet": True,
                    },
                }
            )

    if len(merged) < max_candidates:
        for sec, label in [*chapter_anchors[:4], *comment_anchors[:4]]:
            if any(abs(sec - existing["start"]) <= 20 for existing in merged):
                continue
            rel, _ = lexical_relevance(goal, label, "")
            if has_segments and rel < 0.15:
                continue
            win_start = max(0, int(sec) - 5)
            win_end = int(sec) + 25
            if duration > 0:
                win_end = min(int(duration), win_end)
            merged.append(
                {
                    "start": win_start,
                    "end": max(win_start + 10, win_end),
                    "visual_need": "VERIFY",
                    "score": round(1.0 + rel, 2),
                    "source": "chapter_or_comment",
                    "reason": "Timestamp anchor from description chapters or comments.",
                    "expected_evidence": ["referenced section"],
                    "trigger_excerpt": label,
                    "read_plan": {
                        "transcript_first": not has_segments,
                        "max_frames": 2,
                        "ocr_first": True,
                        "contact_sheet": True,
                    },
                }
            )


def build_evidence_plan(
    segments: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    description: str = "",
    goal: str = "summary",
    duration: float = 0.0,
    danmaku_items: list[dict[str, Any]] | None = None,
    max_candidates: int = 6,
    *,
    title: str = "",
    typename: str = "",
    videoshot_summary: dict[str, Any] | None = None,
    heatmap_spikes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce a token-frugal segment reading plan from subtitles, comments, chapters, and danmaku/heatmap."""
    mode = goal_mode(goal)
    comment_anchors, chapter_anchors = _extract_anchor_timestamps(comments, description, duration)
    raw_candidates = (
        _candidates_from_transcript(segments, comment_anchors, goal, duration) if segments else []
    )
    merged = _merge_nearby_candidates(raw_candidates)
    spikes = detect_danmaku_spikes(danmaku_items or [], duration=duration, max_peaks=4)
    vs_transitions = list((videoshot_summary or {}).get("transitions") or [])
    _append_auxiliary_candidates(
        merged,
        spikes=spikes,
        heatmap_spikes=list(heatmap_spikes or []),
        vs_transitions=vs_transitions,
        chapter_anchors=chapter_anchors,
        comment_anchors=comment_anchors,
        has_segments=bool(segments),
        goal=goal,
        duration=duration,
        max_candidates=max_candidates,
    )

    level_rank = {"REQUIRED": 2, "VERIFY": 1, "TEXT_ONLY": 0}
    merged.sort(key=lambda item: (level_rank.get(item["visual_need"], 0), item["score"]), reverse=True)
    selected = merged[:max_candidates]

    density_hint = detect_visual_density(
        title=title,
        description=description,
        typename=typename,
        segments=segments,
        duration=duration,
        videoshot_summary=videoshot_summary,
    )

    if not selected:
        if density_hint and mode != "AUDIO":
            overall = "VERIFY"
            next_step = density_hint["recommended_action"]
        else:
            overall = "TEXT_ONLY"
            next_step = (
                "No heuristic visual-required windows detected; start with transcript/comments, and still inspect targeted frames if the question depends on on-screen details."
                if segments
                else "No subtitles or strong timestamp peaks; check comments or run a bounded transcript/subtitle_ocr before frames."
            )
    else:
        has_req = any(c["visual_need"] == "REQUIRED" for c in selected)
        overall = "REQUIRED" if has_req else "VERIFY"
        next_step = (
            "Call optogram_read(kind='visual', start, end, max_frames=2..4) only on REQUIRED/VERIFY windows; check OCR/contact_sheet before escalating."
            if segments
            else "No public subtitles; use these danmaku/comment peaks for targeted subtitle_ocr, visual OCR, or bounded transcription instead of blind full-video ASR."
        )

    plan_out: dict[str, Any] = {
        "goal_mode": mode,
        "overall_visual_need": overall,
        "has_subtitles": bool(segments),
        "danmaku_spike_count": len(spikes),
        "candidates": selected,
        "next_step": next_step,
    }
    if videoshot_summary and videoshot_summary.get("status") == "available":
        plan_out["videoshot"] = {
            "tiles_analyzed": videoshot_summary.get("tiles_analyzed", 0),
            "transition_count": len(vs_transitions),
            "bottom_band_activity": videoshot_summary.get("bottom_band_activity", 0.0),
        }
    if density_hint is not None:
        plan_out["visual_density_hint"] = density_hint
    return plan_out
