"""Visual-necessity triage and zero-subtitle danmaku burst detection.

Design principle:
- Lexicons are strictly domain-agnostic closed linguistic classes (spatial/on-screen
  deictics, observable visual-state outcomes, explicit visual-suppression negations,
  hypotheticals, conversational transitions, and spam markers) with bilingual (ZH + EN)
  coverage and ASCII word-boundary matching — no software/STEM vertical noun tables.
- Open-domain visual-density detection relies on structural/statistical signals
  (Bilibili channel typename, speech sparsity `chars_per_sec`, absence of soft
  subtitles, and zero-download videoshot transition/bottom-band activity) rather
  than enumerating domain-specific topic nouns.
- Danmaku Z-score burst detector buckets comments into fixed windows, flags peaks
  exceeding max(3, mu + max(1, sigma)) or dense knowledge markers, gates out
  intro/outro check-in buckets unless signal-dense, and merges adjacent peaks within 15s.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .lexicon_loader import lexicon_tuple
from .ranking import lexical_relevance

GOAL_VISUAL_REQUIRED = lexicon_tuple("signals", "goal_visual_required")
GOAL_AUDIO_MARKERS = lexicon_tuple("signals", "goal_audio_markers")
STRONG_VISUAL_OUTCOMES = lexicon_tuple("signals", "strong_visual_outcomes")
AMBIGUOUS_ISSUE_MARKERS = lexicon_tuple("signals", "ambiguous_issue_markers")
DEICTIC_MARKERS = lexicon_tuple("signals", "deictic_markers")
VISUAL_SUPPRESS_NEGATIONS = lexicon_tuple("signals", "visual_suppress_negations")
HYPOTHETICAL_MARKERS = lexicon_tuple("signals", "hypothetical_markers")
EXCLUSION_PATTERNS = lexicon_tuple("signals", "exclusion_patterns")
DANMAKU_SIGNAL_MARKERS = lexicon_tuple("signals", "danmaku_signal_markers")
DANMAKU_SPAM_MARKERS = lexicon_tuple("signals", "danmaku_spam_markers")
VISUAL_DENSE_TYPENAMES = lexicon_tuple("signals", "visual_dense_typenames")

_ASCII_MARKER_PATTERNS: dict[str, re.Pattern[str]] = {}


def _marker_in_text(marker: str, lower_text: str) -> bool:
    """Match a marker against lowercased text with word boundaries for pure-ASCII tokens."""
    if marker.isascii():
        pat = _ASCII_MARKER_PATTERNS.get(marker)
        if pat is None:
            pat = re.compile(rf"\b{re.escape(marker.lower())}\b")
            _ASCII_MARKER_PATTERNS[marker] = pat
        return pat.search(lower_text) is not None
    return marker.lower() in lower_text


def _find_markers(markers: tuple[str, ...], lower_text: str) -> list[str]:
    return [m for m in markers if _marker_in_text(m, lower_text)]


def normalize_text(text: str) -> str:
    """Lightweight whitespace normalization for ASR/subtitle text."""
    return re.sub(r"\s+", " ", (text or "").strip())


def goal_mode(goal: str) -> str:
    lower = (goal or "").lower()
    if any(_marker_in_text(marker, lower) for marker in GOAL_AUDIO_MARKERS):
        return "AUDIO"
    if any(_marker_in_text(marker, lower) for marker in GOAL_VISUAL_REQUIRED):
        return "VISUAL_BIASED"
    return "BALANCED"


def _parse_mmss(text: str) -> float | None:
    parts = text.split(":")
    if len(parts) not in {2, 3}:
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    return float(nums[0] * 3600 + nums[1] * 60 + nums[2])


def classify_window_text(
    text: str,
    goal: str = "",
    has_comment_anchor: bool = False,
) -> dict[str, Any]:
    """Classify a normalized transcript window into REQUIRED / VERIFY / TEXT_ONLY."""
    norm = normalize_text(text)
    lower = norm.lower()
    mode = goal_mode(goal)

    if mode == "AUDIO":
        return {
            "visual_need": "TEXT_ONLY",
            "score": 0.0,
            "reason": "Goal asks for audio/tone cues rather than video frames.",
            "expected_evidence": ["audio"],
        }

    if any(_marker_in_text(neg, lower) for neg in VISUAL_SUPPRESS_NEGATIONS):
        return {
            "visual_need": "TEXT_ONLY",
            "score": 0.0,
            "reason": "Speaker explicitly indicates visuals are unnecessary.",
            "expected_evidence": [],
        }

    strong_hits = _find_markers(STRONG_VISUAL_OUTCOMES, lower)
    ambiguous_issue_hits = _find_markers(AMBIGUOUS_ISSUE_MARKERS, lower)
    deictic_hits = _find_markers(DEICTIC_MARKERS, lower)
    excluded = any(_marker_in_text(p, lower) for p in EXCLUSION_PATTERNS)
    hypothetical = any(_marker_in_text(h, lower) for h in HYPOTHETICAL_MARKERS)

    if excluded and not strong_hits:
        return {
            "visual_need": "TEXT_ONLY",
            "score": 0.0,
            "reason": "Conversational transition or channel outro; transcript is sufficient.",
            "expected_evidence": [],
        }

    reasons: list[str] = []
    evidence: list[str] = []
    anchored_issue = bool(ambiguous_issue_hits and deictic_hits)
    goal_rel = lexical_relevance(goal, norm, "")[0] if goal else 0.0
    goal_matched = goal_rel >= 0.25

    if strong_hits:
        reasons.append(f"visible outcome/defect ({', '.join(strong_hits[:2])})")
        evidence.append("visual state/error")
    elif anchored_issue:
        reasons.append(f"on-screen issue ({ambiguous_issue_hits[0]})")
        evidence.append("visual state/error")

    if deictic_hits:
        reasons.append(f"on-screen reference ({deictic_hits[0]})")
        evidence.append("on-screen detail")

    if has_comment_anchor:
        reasons.append("referenced in comments")
    if hypothetical:
        reasons.append("hypothetical phrasing")

    cue_count = (
        int(bool(strong_hits))
        + int(anchored_issue)
        + len(deictic_hits)
        + int(has_comment_anchor)
        + int(goal_matched)
    )
    if strong_hits and (not hypothetical or bool(deictic_hits)):
        level = "REQUIRED"
    elif mode == "VISUAL_BIASED" and (deictic_hits or anchored_issue) and not hypothetical:
        level = "REQUIRED"
    elif deictic_hits and (anchored_issue or len(deictic_hits) >= 3) and not hypothetical:
        level = "REQUIRED"
    elif (
        (anchored_issue or (deictic_hits and (len(deictic_hits) >= 2 or has_comment_anchor or goal_matched)))
        and not hypothetical
    ):
        level = "VERIFY"
    else:
        level = "TEXT_ONLY"

    dedup_evidence = list(dict.fromkeys(evidence))[:3]
    return {
        "visual_need": level,
        "score": float(cue_count) if level != "TEXT_ONLY" else 0.0,
        "reason": "; ".join(reasons) if reasons else "No visual cue detected in this text.",
        "expected_evidence": dedup_evidence,
    }


def detect_danmaku_spikes(
    danmaku_items: list[dict[str, Any]],
    duration: float = 0.0,
    bucket_seconds: int = 30,
    max_peaks: int = 4,
) -> list[dict[str, Any]]:
    """Find high-density or signal-rich danmaku time buckets without downloading media."""
    if not danmaku_items:
        return []
    buckets: dict[int, list[str]] = {}
    max_time = duration or 0.0
    for item in danmaku_items:
        t = float(item.get("time") or 0.0)
        text = str(item.get("text") or "").strip()
        lower_t = text.lower()
        if t < 0 or not text or any(_marker_in_text(spam, lower_t) for spam in DANMAKU_SPAM_MARKERS):
            continue
        max_time = max(max_time, t)
        idx = int(t // bucket_seconds)
        buckets.setdefault(idx, []).append(text)

    if not buckets:
        return []

    total_buckets = max(1, int(math.ceil(max_time / bucket_seconds)))
    counts = [len(buckets.get(i, [])) for i in range(total_buckets)]
    mean_count = sum(counts) / len(counts)
    variance = sum((c - mean_count) ** 2 for c in counts) / len(counts)
    std_count = math.sqrt(variance)
    threshold = max(3.0, mean_count + max(1.0, std_count))

    raw_peaks: list[dict[str, Any]] = []
    for idx, texts in buckets.items():
        count = len(texts)
        signal_texts = [
            t for t in texts if any(_marker_in_text(marker, t.lower()) for marker in DANMAKU_SIGNAL_MARKERS)
        ]
        signal_hits = len(signal_texts)
        if count < threshold and signal_hits < 2:
            continue
        start_s = idx * bucket_seconds
        # Gate out intro/outro check-in buckets on long videos (>=3 min) unless signal-rich
        if max_time >= 180 and (start_s == 0 or start_s >= max_time - 45) and signal_hits < 3:
            continue
        z_score = max(0.0, (count - mean_count) / max(std_count, 1.0))
        peak_score = round(z_score + signal_hits, 2)
        if peak_score <= 0.0:
            continue
        samples = list(dict.fromkeys([*signal_texts, *texts]))[:3]
        raw_peaks.append(
            {
                "start": start_s,
                "end": min((idx + 1) * bucket_seconds, int(max_time) + 5) if max_time else (idx + 1) * bucket_seconds,
                "danmaku_count": count,
                "signal_hits": signal_hits,
                "score": peak_score,
                "sample_danmaku": [s[:60] for s in samples],
            }
        )

    raw_peaks.sort(key=lambda item: item["score"], reverse=True)
    merged: list[dict[str, Any]] = []
    for peak in raw_peaks:
        attached = False
        for existing in merged:
            if peak["start"] <= existing["end"] + 15 and peak["end"] >= existing["start"] - 15:
                existing["start"] = min(existing["start"], peak["start"])
                existing["end"] = max(existing["end"], peak["end"])
                existing["danmaku_count"] += peak["danmaku_count"]
                existing["signal_hits"] += peak["signal_hits"]
                existing["score"] = max(existing["score"], peak["score"])
                for sample in peak["sample_danmaku"]:
                    if sample not in existing["sample_danmaku"] and len(existing["sample_danmaku"]) < 4:
                        existing["sample_danmaku"].append(sample)
                attached = True
                break
        if not attached:
            merged.append(peak)
        if len(merged) >= max_peaks * 2:
            break

    merged.sort(key=lambda item: item["score"], reverse=True)
    return merged[:max_peaks]


def detect_visual_density(
    *,
    title: str = "",
    description: str = "",
    typename: str = "",
    segments: list[dict[str, Any]] | None = None,
    duration: float = 0.0,
    videoshot_summary: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Detect visually dense or silent/sparse-speech videos from structural & statistical signals."""
    del title, description  # Open-domain visual density avoids brittle topic-noun enumeration
    if typename and any(tn in typename for tn in VISUAL_DENSE_TYPENAMES):
        return {
            "category": "visual_channel",
            "matched": [typename],
            "reason": f"Video channel ({typename}) is typically visual-first.",
            "recommended_action": (
                "Transcript alone may miss essential visual information; verify key moments with "
                "optogram_read(kind='visual')."
            ),
        }

    segs = segments or []
    chars_per_sec: float | None = None
    if duration >= 60:
        if not segs:
            return {
                "category": "no_subtitles",
                "matched": ["no_subtitle_track"],
                "reason": "No soft subtitle track available; video may contain burned-in bottom subtitles or purely visual demonstrations.",
                "recommended_action": (
                    "Try optogram_read(kind='subtitle_ocr', start, end) on a key window for low-cost burned-in subtitle "
                    "extraction before escalating to local Whisper ASR or dense visual frames."
                ),
            }
        total_chars = sum(len(str(s.get("text") or "").strip()) for s in segs)
        chars_per_sec = total_chars / max(duration, 1.0)
        if chars_per_sec < 0.8:
            return {
                "category": "sparse_speech",
                "matched": [f"{chars_per_sec:.2f}_chars_per_sec"],
                "reason": "Very sparse spoken text relative to duration; likely visual demo, BGM showcase, or silent tutorial.",
                "recommended_action": (
                    "Do not assume transcript covers the whole video; inspect key windows with "
                    "optogram_read(kind='visual') or optogram_read(kind='subtitle_ocr')."
                ),
            }

    if videoshot_summary and videoshot_summary.get("status") == "available":
        transitions = list(videoshot_summary.get("transitions") or [])
        tiles = int(videoshot_summary.get("tiles_analyzed") or 0)
        bottom_activity = float(videoshot_summary.get("bottom_band_activity") or 0.0)
        transition_rate = len(transitions) / max(tiles, 1)
        if (tiles >= 6 and len(transitions) >= 4 and transition_rate >= 0.25) or (
            bottom_activity >= 0.14 and (chars_per_sec is None or chars_per_sec < 2.0)
        ):
            return {
                "category": "high_visual_activity",
                "matched": [
                    f"transitions={len(transitions)}/{tiles}",
                    f"bottom_band={bottom_activity:.2f}",
                ],
                "reason": "Videoshot sprites show frequent visual transitions or strong on-screen text/subtitle activity.",
                "recommended_action": (
                    "Inspect top videoshot transition windows with optogram_read(kind='visual') or "
                    "optogram_read(kind='subtitle_ocr') rather than relying on transcript alone."
                ),
            }
    return None
