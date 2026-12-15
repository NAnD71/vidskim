"""Automated ground-truth evaluation for `optogram_plan` visual necessity labels.

Measures whether `optogram_plan` misses windows where on-screen OCR actually contains
information absent from the spoken transcript (`TEXT_ONLY` false-negative rate).

Usage:
    # Run live automated ground-truth check on real public Bilibili videos
    python scripts/eval_plan_ground_truth.py --bvids BV1bBbK6kE14 BV15PVb6gE11 --json-out plan_eval.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from optogram.paths import Paths
from optogram.service import OptogramService

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-z0-9_+#.-]{2,}")
_NOISE_TOKENS = frozenset(
    {
        "bilibili",
        "1080p",
        "720p",
        "480p",
        "360p",
        "4k",
        "60fps",
        "hd",
        "vip",
        "up",
        "bv",
        "http",
        "https",
        "www",
        "com",
    }
)

DEFAULT_EVAL_VIDEOS: list[tuple[str, str]] = [
    ("BV1bBbK6kE14", "理解核心操作步骤和画面细节"),
    ("BV1LD4y1j7Dz", "理解 TCP 拥塞控制原理和示意图"),
    ("BV1USMEzgEqU", "角色布线和重拓扑实操"),
    ("BV1THKyzBER6", "从零配置 Docker Compose 实战"),
    ("BV15aytzcENP", "事实核查技术细节与关键结论"),
]


def _tokenize_for_novelty(text: str) -> set[str]:
    """Extract normalized CJK 2-grams and ASCII tokens while dropping trivial UI/timestamp noise."""
    lower = (text or "").lower()
    tokens: set[str] = set()
    for match in _ASCII_TOK_RE.findall(lower):
        tok = match.strip("._-+")
        if len(tok) < 2 or tok.isdigit() or tok in _NOISE_TOKENS:
            continue
        tokens.add(tok)
    for run in _CJK_RUN_RE.findall(lower):
        if len(run) == 1:
            continue
        for idx in range(len(run) - 1):
            tokens.add(run[idx : idx + 2])
    return tokens


def extract_novel_ocr_tokens(
    ocr_text: str,
    transcript_text: str,
    *,
    min_novel_tokens: int = 8,
    min_novel_ratio: float = 0.25,
) -> dict[str, Any]:
    """Check whether on-screen OCR contains substantive tokens absent from the window transcript."""
    ocr_tokens = _tokenize_for_novelty(ocr_text)
    if not ocr_tokens:
        return {
            "ocr_token_count": 0,
            "novel_token_count": 0,
            "novel_ratio": 0.0,
            "has_visual_info": False,
            "sample_novel": [],
        }
    tr_tokens = _tokenize_for_novelty(transcript_text)
    novel = sorted(ocr_tokens - tr_tokens)
    novel_ratio = len(novel) / max(len(ocr_tokens), 1)
    has_visual_info = len(novel) >= min_novel_tokens and novel_ratio >= min_novel_ratio
    return {
        "ocr_token_count": len(ocr_tokens),
        "novel_token_count": len(novel),
        "novel_ratio": round(novel_ratio, 4),
        "has_visual_info": has_visual_info,
        "sample_novel": novel[:12],
    }


def evaluate_plan_against_ground_truth(
    plan: dict[str, Any],
    gt_windows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare `optogram_plan` window predictions against OCR-derived ground truth.

    Computes both window-level candidate recall and the critical `text_only_fn_rate`
    (fraction of visually informative windows that `optogram_plan` failed to flag).
    """
    candidates = [
        c
        for c in (plan.get("candidates") or [])
        if str(c.get("visual_need") or "") in {"REQUIRED", "VERIFY"}
    ]
    has_density_hint = bool(plan.get("visual_density_hint"))

    tp = fp = fn = tn = 0
    fn_with_hint = 0
    window_rows: list[dict[str, Any]] = []

    for win in gt_windows:
        start = float(win["start"])
        end = float(win["end"])
        gt_pos = bool(win["has_visual_info"])
        matched_cands = [
            c
            for c in candidates
            if float(c.get("start", 0.0)) < end and float(c.get("end", 0.0)) > start
        ]
        pred_pos = bool(matched_cands)
        if gt_pos and pred_pos:
            tp += 1
        elif gt_pos and not pred_pos:
            fn += 1
            if not has_density_hint:
                fn_with_hint += 1
        elif not gt_pos and pred_pos:
            fp += 1
        else:
            tn += 1
        window_rows.append(
            {
                "start": int(start),
                "end": int(end),
                "gt_visual": gt_pos,
                "plan_flagged": pred_pos,
                "plan_level": matched_cands[0]["visual_need"] if matched_cands else "TEXT_ONLY",
                "novel_token_count": win.get("novel_token_count", 0),
                "novel_ratio": win.get("novel_ratio", 0.0),
            }
        )

    gt_pos_total = tp + fn
    pred_pos_total = tp + fp
    gt_neg_total = tn + fp
    return {
        "total_windows": len(gt_windows),
        "gt_visual_windows": gt_pos_total,
        "plan_flagged_windows": pred_pos_total,
        "overall_visual_need": plan.get("overall_visual_need"),
        "has_density_hint": has_density_hint,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(tp / pred_pos_total, 4) if pred_pos_total else None,
        "recall": round(tp / gt_pos_total, 4) if gt_pos_total else None,
        "text_only_fn_rate": round(fn / gt_pos_total, 4) if gt_pos_total else 0.0,
        "text_only_fn_rate_with_hint": round(fn_with_hint / gt_pos_total, 4) if gt_pos_total else 0.0,
        "false_positive_rate": round(fp / gt_neg_total, 4) if gt_neg_total else 0.0,
        "windows": window_rows,
    }


def _sample_windows(duration: float, *, window_seconds: int = 60, max_windows: int = 6) -> list[tuple[int, int]]:
    dur = max(int(duration), window_seconds)
    total_slots = max(1, dur // window_seconds)
    if total_slots <= max_windows:
        return [
            (i * window_seconds, min(dur, (i + 1) * window_seconds))
            for i in range(total_slots)
        ]
    step = (dur - window_seconds) / max(max_windows - 1, 1)
    windows: list[tuple[int, int]] = []
    for i in range(max_windows):
        s = int(round(i * step))
        e = min(dur, s + window_seconds)
        if e > s:
            windows.append((s, e))
    return windows


async def run_live_plan_ground_truth(
    videos: list[tuple[str, str]],
    *,
    window_seconds: int = 60,
    max_windows: int = 5,
    max_frames: int = 3,
    min_novel_tokens: int = 8,
    min_novel_ratio: float = 0.25,
) -> dict[str, Any]:
    """Run live OCR ground-truth validation of `optogram_plan` across real public videos."""
    per_video: list[dict[str, Any]] = []
    agg_tp = agg_fp = agg_fn = agg_tn = agg_fn_hint = 0

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        svc = OptogramService(Paths.resolve(Path(td)))
        sid = "plan_gt_eval"

        for bvid, goal in videos:
            opened = await svc.open(bvid, session_id=sid, goal=goal, depth="standard")
            if not opened.get("video_id"):
                per_video.append({"bvid": bvid, "status": "open_failed", "errors": opened.get("errors")})
                continue
            video_id = opened["video_id"]
            duration = float(opened.get("duration_seconds") or 0.0)
            plan = await svc.plan(video_id, session_id=sid, goal=goal)
            windows = _sample_windows(duration, window_seconds=window_seconds, max_windows=max_windows)
            gt_windows: list[dict[str, Any]] = []

            for start_s, end_s in windows:
                tr_res = await svc.read(video_id, kind="transcript", start=start_s, end=end_s, session_id=sid)
                tr_text = str(tr_res.get("transcript") or "")
                vis_res = await svc.read(
                    video_id,
                    kind="visual",
                    start=start_s,
                    end=end_s,
                    max_frames=max_frames,
                    session_id=sid,
                )
                ocr_text = str(vis_res.get("report") or "").strip()
                if not ocr_text and vis_res.get("ocr"):
                    ocr_text = "\n".join(
                        str(item.get("text") or "")
                        for item in (vis_res.get("ocr") or [])
                        if item.get("text")
                    )
                novelty = extract_novel_ocr_tokens(
                    ocr_text,
                    tr_text,
                    min_novel_tokens=min_novel_tokens,
                    min_novel_ratio=min_novel_ratio,
                )
                gt_windows.append({"start": start_s, "end": end_s, **novelty})

            eval_res = evaluate_plan_against_ground_truth(plan, gt_windows)
            agg_tp += eval_res["tp"]
            agg_fp += eval_res["fp"]
            agg_fn += eval_res["fn"]
            agg_tn += eval_res["tn"]
            if not eval_res["has_density_hint"]:
                agg_fn_hint += eval_res["fn"]
            per_video.append(
                {
                    "bvid": bvid,
                    "title": opened.get("title"),
                    "duration_seconds": int(duration),
                    "has_subtitles": plan.get("has_subtitles"),
                    **eval_res,
                }
            )

    gt_pos_total = agg_tp + agg_fn
    pred_pos_total = agg_tp + agg_fp
    summary = {
        "videos_evaluated": sum(1 for v in per_video if "total_windows" in v),
        "total_windows": agg_tp + agg_fp + agg_fn + agg_tn,
        "gt_visual_windows": gt_pos_total,
        "tp": agg_tp,
        "fp": agg_fp,
        "fn": agg_fn,
        "tn": agg_tn,
        "precision": round(agg_tp / pred_pos_total, 4) if pred_pos_total else None,
        "recall": round(agg_tp / gt_pos_total, 4) if gt_pos_total else None,
        "text_only_fn_rate": round(agg_fn / gt_pos_total, 4) if gt_pos_total else 0.0,
        "text_only_fn_rate_with_hint": round(agg_fn_hint / gt_pos_total, 4) if gt_pos_total else 0.0,
    }
    return {"summary": summary, "videos": per_video}


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Automated OCR ground-truth evaluation for optogram_plan")
    parser.add_argument("--bvids", nargs="*", help="BV IDs to evaluate (defaults to 5 diverse knowledge videos)")
    parser.add_argument("--goal", default="理解核心步骤、图表与画面细节", help="Goal passed to optogram_plan")
    parser.add_argument("--window-seconds", type=int, default=60)
    parser.add_argument("--max-windows", type=int, default=5)
    parser.add_argument("--max-frames", type=int, default=3)
    parser.add_argument("--json-out", type=Path, help="Optional JSON output path")
    args = parser.parse_args()

    videos = [(bv, args.goal) for bv in args.bvids] if args.bvids else DEFAULT_EVAL_VIDEOS
    report = asyncio.run(
        run_live_plan_ground_truth(
            videos,
            window_seconds=args.window_seconds,
            max_windows=args.max_windows,
            max_frames=args.max_frames,
        )
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
