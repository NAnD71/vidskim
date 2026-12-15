"""Live & offline closed-loop evaluation benchmark for optogram.

Usage:
    # Deterministic offline closed-loop eval (topic chapters, FTS5 recall, coverage honesty, Video IR, token budget)
    python scripts/benchmark.py --mode offline

    # Live 20-query Bilibili search + SlowFast videoshot/danmaku plan benchmark
    python scripts/benchmark.py --mode live [--limit 20] [--max-avg-tokens 2000] [--json-out report.json]

    # Run both offline + live
    python scripts/benchmark.py --mode all --limit 10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import statistics
import sys
import tempfile
from pathlib import Path
from typing import Any

from optogram.intelligence import ranking
from optogram.paths import Paths
from optogram.service import OptogramService
from optogram.service.formatting import format_published_date
from optogram.service.usage import count_tokens_real

BENCHMARK_QUERIES: list[tuple[str, str, str, list[str]]] = [
    # howto (5)
    ("howto", "Claude Code 教程", "实操教程和工作流", ["Claude Code 工作流 实战"]),
    ("howto", "Blender 拓扑 建模 教程", "角色布线和重拓扑实操", ["Blender 角色布线 重拓扑"]),
    ("howto", "AI 3D 建模 工作流", "对比主流 AI 3D 建模实战管线", ["ComfyUI 3D 建模 工作流"]),
    ("howto", "Docker Compose 部署 实战教程", "从零配置多容器服务", ["Docker Compose 教程"]),
    ("howto", "Git rebase 教程 实战", "理解并安全使用 rebase 和冲突解决", ["Git rebase merge 区别"]),
    # learn (5)
    ("learn", "Transformer 注意力机制 原理", "理解 Self-Attention 数学与直觉", ["Self-Attention 推导"]),
    ("learn", "为什么量子计算能破解RSA加密", "理解 Shor 算法核心原理", ["Shor算法 量子计算 原理"]),
    ("learn", "Linux 虚拟内存 页表 原理", "理解页表、TLB与缺页异常", ["操作系统 虚拟内存 讲解"]),
    ("learn", "TCP 三次握手 拥塞控制 原理", "深入理解 TCP 可靠传输机制", ["TCP 拥塞控制 动画"]),
    ("learn", "SQLite WAL 原理 B+树", "理解数据库事务与索引底层", ["SQLite 底层原理"]),
    # fact_check (5)
    ("fact_check", "黎曼猜想 Claude 解决", "事实核查，优先一手资料和严谨解析", ["Lean 黎曼猜想 形式化证明"]),
    ("fact_check", "室温超导 LK99 复现 结果", "核查学术复现结论与争议", ["LK99 物理 复现"]),
    ("fact_check", "AI 编程 取代 程序员 实测", "区分夸大宣传与真实工程局限", ["AI 编程 局限性 分析"]),
    ("fact_check", "固态电池 量产 进展 科普", "核查当前技术瓶颈与时间线", ["全固态电池 原理 瓶颈"]),
    ("fact_check", "WebAssembly 替代 JavaScript 真相", "事实核查技术定位与边界", ["WASM 原理 适用场景"]),
    # review (5)
    ("review", "本地部署 大模型 显卡 对比 推荐", "对比消费级显卡性价比与显存局限", ["消费级显卡 本地大模型 评测"]),
    ("review", "开源 代码模型 编程能力 横评 对比", "实测对比主流开源编程模型", ["本地编程模型 评测"]),
    ("review", "机械键盘 客制化 轴体 对比 避坑", "对比常见轴体手感与避坑点", ["机械键盘 选购 避坑"]),
    ("review", "NAS 飞牛 群晖 威联通 对比 评测", "对比家用 NAS 系统优缺点", ["家用 NAS 系统 对比"]),
    ("review", "4K 显示器 编程 护眼 推荐 对比", "对比编程文字清晰度与性价比", ["4K 显示器 选购 评测"]),
]


def compute_ndcg_at_k(ranked_bvids: list[str], grades: dict[str, float], k: int = 5) -> float:
    """Compute nDCG@k given ranked BV IDs and human relevance grades (0..3, supports multi-judge means)."""
    if not grades or k <= 0:
        return 0.0
    dcg = 0.0
    for idx, bvid in enumerate(ranked_bvids[:k], start=1):
        rel = max(0.0, float(grades.get(bvid, 0.0)))
        if rel > 0:
            dcg += (2.0**rel - 1.0) / math.log2(idx + 1)
    ideal_rels = sorted((max(0.0, float(v)) for v in grades.values() if float(v) > 0), reverse=True)[:k]
    idcg = sum((2.0**rel - 1.0) / math.log2(idx + 1) for idx, rel in enumerate(ideal_rels, start=1))
    return round(dcg / idcg, 4) if idcg > 0 else 0.0


def compute_bpref(
    ranked_bvids: list[str],
    grades: dict[str, float],
    *,
    useful_grade: float = 2.0,
) -> float | None:
    """Compute TREC bpref (Buckley & Voorhees, SIGIR 2004), robust to incomplete judgments."""
    rel_set = {bv for bv, g in grades.items() if float(g) >= useful_grade}
    nonrel_set = {bv for bv, g in grades.items() if float(g) < useful_grade}
    r_cnt = len(rel_set)
    if r_cnt == 0:
        return None
    n_cnt = len(nonrel_set)
    denom = min(r_cnt, n_cnt) if n_cnt > 0 else 0
    seen_nonrel = 0
    total = 0.0
    for bv in ranked_bvids:
        if bv in nonrel_set:
            seen_nonrel += 1
        elif bv in rel_set:
            if denom == 0:
                total += 1.0
            else:
                total += 1.0 - (min(seen_nonrel, r_cnt) / denom)
    return round(total / r_cnt, 4)


def score_relevance_judgments(
    rows: list[dict[str, Any]],
    judgments: dict[str, dict[str, float]],
    *,
    k: int = 5,
    hit_k: int = 3,
    recall_k: int = 10,
    useful_grade: float = 2.0,
) -> dict[str, Any]:
    """Evaluate search rows against human relevance judgments (`query -> {bvid: 0..3}`).

    Tracks:
    - `bpref`: incomplete-judgment-safe preference metric (Buckley & Voorhees, SIGIR 2004).
    - `condensed_ndcg_at_5`: nDCG@5 over judged candidates only (Sakai, 2007).
    - `recall_at_10`: fraction of known useful videos (`grade >= 2`) included in Top-10.
    - `hit_at_3`: whether Top-3 contains at least one useful video (`grade >= 2`).
    - `ndcg_at_5`: pessimistic Top-5 ranking quality (unjudged treated as 0).
    - `unjudged_at_10`: fraction of returned Top-10 candidates lacking a human grade.
    """
    ndcgs: list[float] = []
    condensed_ndcgs: list[float] = []
    bprefs: list[float] = []
    hits: list[int] = []
    recalls: list[float] = []
    unjudged_rates: list[float] = []
    for row in rows:
        query = str(row.get("query") or "")
        grades = judgments.get(query)
        if not grades:
            continue
        ranked = list(row.get("top_bvids") or [])
        if not ranked and row.get("top_bvid"):
            ranked = [str(row["top_bvid"])]
        ndcg = compute_ndcg_at_k(ranked, grades, k=k)
        condensed_ranked = [bv for bv in ranked if bv in grades]
        condensed_ndcg = compute_ndcg_at_k(condensed_ranked, grades, k=k)
        bp = compute_bpref(ranked, grades, useful_grade=useful_grade)
        hit = 1 if any(float(grades.get(bvid, 0.0)) >= useful_grade for bvid in ranked[:hit_k]) else 0
        useful_bvids = {bv for bv, g in grades.items() if float(g) >= useful_grade}
        top_recall = ranked[:recall_k]
        if useful_bvids:
            recall = len(useful_bvids.intersection(top_recall)) / len(useful_bvids)
            recalls.append(recall)
            row["recall_at_10"] = round(recall, 4)
        unjudged = sum(1 for bv in top_recall if bv not in grades) / max(len(top_recall), 1)
        unjudged_rates.append(unjudged)
        row["unjudged_at_10"] = round(unjudged, 4)
        row["ndcg_at_5"] = ndcg
        row["condensed_ndcg_at_5"] = condensed_ndcg
        if bp is not None:
            row["bpref"] = bp
            bprefs.append(bp)
        row["hit_at_3"] = bool(hit)
        ndcgs.append(ndcg)
        condensed_ndcgs.append(condensed_ndcg)
        hits.append(hit)
    if not ndcgs:
        return {
            "labeled_queries": 0,
            "ndcg_at_5": None,
            "condensed_ndcg_at_5": None,
            "bpref": None,
            "hit_at_3": None,
            "recall_at_10": None,
            "unjudged_at_10": None,
        }
    return {
        "labeled_queries": len(ndcgs),
        "ndcg_at_5": round(statistics.mean(ndcgs), 4),
        "condensed_ndcg_at_5": round(statistics.mean(condensed_ndcgs), 4),
        "bpref": round(statistics.mean(bprefs), 4) if bprefs else None,
        "hit_at_3": round(statistics.mean(hits), 4),
        "recall_at_10": round(statistics.mean(recalls), 4) if recalls else None,
        "unjudged_at_10": round(statistics.mean(unjudged_rates), 4) if unjudged_rates else None,
    }


def _parse_single_judgment_doc(raw: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Parse one annotator's judgment JSON into `{query: {bvid: grade}}`."""
    parsed: dict[str, dict[str, float]] = {}
    if "queries" in raw and isinstance(raw["queries"], list):
        for entry in raw["queries"]:
            query = str(entry.get("query") or "")
            if not query:
                continue
            for cand in entry.get("candidates") or []:
                bvid = str(cand.get("bvid") or "")
                grade = cand.get("grade")
                if bvid and grade is not None:
                    parsed.setdefault(query, {})[bvid] = float(grade)
        return parsed
    for query, mapping in raw.items():
        if str(query).startswith("_") or not isinstance(mapping, dict):
            continue
        for bvid, val in mapping.items():
            if val is not None:
                parsed.setdefault(str(query), {})[str(bvid)] = float(val)
    return parsed


def load_judgments_with_meta(
    source: Path | dict[str, Any],
) -> tuple[dict[str, dict[str, float]], dict[str, Any]]:
    """Load judgments from a directory of per-annotator JSON files, a single file, or a dict.

    Directory mode skips files starting with `_` (such as `_template.json`) so collaborators can
    each commit their own `<name>.json` with zero Git merge conflicts.
    """
    merged_lists: dict[str, dict[str, list[float]]] = {}
    annotators: list[str] = []

    def _accumulate(parsed: dict[str, dict[str, float]]) -> None:
        for q, bv_map in parsed.items():
            for bv, score in bv_map.items():
                merged_lists.setdefault(q, {}).setdefault(bv, []).append(score)

    if isinstance(source, Path):
        if source.is_dir():
            files = sorted(p for p in source.glob("*.json") if not p.name.startswith("_"))
            for file_path in files:
                doc = json.loads(file_path.read_text(encoding="utf-8"))
                parsed = _parse_single_judgment_doc(doc)
                if parsed:
                    annotators.append(file_path.stem)
                    _accumulate(parsed)
        elif source.is_file():
            doc = json.loads(source.read_text(encoding="utf-8"))
            parsed = _parse_single_judgment_doc(doc)
            if parsed:
                annotators.append(source.stem)
                _accumulate(parsed)
    else:
        _accumulate(_parse_single_judgment_doc(source))

    aggregated: dict[str, dict[str, float]] = {}
    overlap_diffs: list[float] = []
    for q, bv_map in merged_lists.items():
        aggregated[q] = {}
        for bv, scores in bv_map.items():
            aggregated[q][bv] = round(statistics.mean(scores), 4)
            if len(scores) >= 2:
                # Mean pairwise absolute difference for inter-annotator agreement diagnostics
                pair_diffs = [
                    abs(scores[i] - scores[j])
                    for i in range(len(scores))
                    for j in range(i + 1, len(scores))
                ]
                overlap_diffs.append(statistics.mean(pair_diffs))

    meta: dict[str, Any] = {
        "annotators": annotators,
        "annotator_count": len(annotators),
        "overlap_items": len(overlap_diffs),
        "mean_abs_diff": round(statistics.mean(overlap_diffs), 4) if overlap_diffs else None,
    }
    return aggregated, meta


def load_judgments(source: Path | dict[str, Any]) -> dict[str, dict[str, float]]:
    """Parse judgments from a dict, single JSON file, or directory of per-annotator JSON files."""
    aggregated, _ = load_judgments_with_meta(source)
    return aggregated


def build_label_template(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a human-readable labeling JSON file from live benchmark rows."""
    return {
        "_guide": {
            "3": "Very relevant & high-value (directly answers goal; solid depth/tutorial/primary source)",
            "2": "Useful (matches goal well, worth watching)",
            "1": "Borderline / shallow / partial match",
            "0": "Irrelevant / clickbait / low-effort repost",
            "null": "Unlabeled (skipped during scoring)",
        },
        "queries": [
            {
                "query": row["query"],
                "goal": row.get("goal", ""),
                "expected_intent": row.get("expected_intent", ""),
                "candidates": [
                    {
                        "rank": idx,
                        "bvid": cand["bvid"],
                        "title": cand["title"],
                        "author": cand["author"],
                        "duration_seconds": cand.get("duration_seconds", 0),
                        "play_count": cand.get("play_count", 0),
                        "save_rate": cand.get("save_rate", 0.0),
                        "url": f"https://www.bilibili.com/video/{cand['bvid']}",
                        "grade": None,
                    }
                    for idx, cand in enumerate(row.get("top_candidates") or [], start=1)
                ],
            }
            for row in rows
        ],
    }


async def run_benchmark(
    max_queries: int,
    *,
    judgments: dict[str, dict[str, int]] | None = None,
    delay_seconds: float = 0.0,
    capture_snapshot: bool = False,
) -> dict[str, Any]:
    cases = BENCHMARK_QUERIES[:max_queries]
    rows: list[dict[str, Any]] = []
    snapshot_cases: list[dict[str, Any]] = []
    tokenizer_name = "unknown"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        svc = OptogramService(Paths.resolve(Path(td)))
        orig_client_factory = svc._client
        recorded_channels: dict[str, list[dict[str, Any]]] = {}

        if capture_snapshot:
            def _recording_client_factory(sid: str):
                real_client = orig_client_factory(sid)
                orig_search = real_client.search_videos

                async def _wrapped_search(
                    query: str,
                    session_id: str,
                    page: int = 1,
                    limit: int = 20,
                    order: str | None = None,
                    allow_credential_fallback: bool = False,
                ):
                    items = await orig_search(
                        query,
                        session_id,
                        page=page,
                        limit=limit,
                        order=order,
                        allow_credential_fallback=allow_credential_fallback,
                    )
                    key = f"{query}||{order or 'totalrank'}"
                    recorded_channels[key] = items
                    return items

                real_client.search_videos = _wrapped_search  # type: ignore[method-assign]
                return real_client

            svc._client = _recording_client_factory  # type: ignore[method-assign]

        for idx, (expected_intent, query, goal, related) in enumerate(cases, start=1):
            if idx > 1 and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            recorded_channels = {}
            session_id = f"bench_{idx}"
            t_search = asyncio.get_running_loop().time()
            search_res = await svc.search(
                query,
                session_id=session_id,
                goal=goal,
                related_queries=related,
                limit=10,
                probe=2,
            )
            search_ms = int((asyncio.get_running_loop().time() - t_search) * 1000)
            results = search_res.get("results") or []
            top = results[0] if results else None
            probed = [r["probe"] for r in results if isinstance(r.get("probe"), dict)]
            probe_ok = sum(1 for p in probed if p.get("status") == "ok")
            sub_available = sum(1 for p in probed if p.get("transcript_status") == "available")
            comm_available = sum(
                1 for p in probed if p.get("status") == "ok" and p.get("comments_status", "available") == "available"
            )

            search_json = json.dumps(search_res, ensure_ascii=False)
            search_tokens, tokenizer_name = count_tokens_real(search_json)
            search_chars = len(search_json)

            plan_tokens = 0
            plan_chars = 0
            plan_ms = 0
            plan_need = None
            danmaku_ok = False
            videoshot_ok = False
            videoshot_transitions = 0
            if top:
                t_plan = asyncio.get_running_loop().time()
                plan = await svc.plan(top["bvid"], goal=goal, session_id=session_id, max_candidates=4)
                plan_ms = int((asyncio.get_running_loop().time() - t_plan) * 1000)
                plan_json = json.dumps(plan, ensure_ascii=False)
                plan_tokens, _ = count_tokens_real(plan_json)
                plan_chars = len(plan_json)
                plan_need = plan.get("overall_visual_need")
                danmaku_ok = (plan.get("danmaku") or {}).get("status") == "available"
                vs = plan.get("videoshot") or {}
                videoshot_ok = bool(vs.get("tiles_analyzed"))
                videoshot_transitions = int(vs.get("transition_count") or 0)

            if capture_snapshot:
                snapshot_cases.append(
                    {
                        "expected_intent": expected_intent,
                        "query": query,
                        "goal": goal,
                        "related_queries": related,
                        "channels": recorded_channels,
                    }
                )

            rows.append(
                {
                    "query": query,
                    "goal": goal,
                    "expected_intent": expected_intent,
                    "inferred_intent": search_res.get("intent"),
                    "status": search_res.get("status"),
                    "pool": search_res.get("candidate_count", 0),
                    "returned": search_res.get("result_count", 0),
                    "search_chars": search_chars,
                    "plan_chars": plan_chars,
                    "search_tokens": search_tokens,
                    "plan_tokens": plan_tokens,
                    "total_tokens": search_tokens + plan_tokens,
                    "search_ms": search_ms,
                    "plan_ms": plan_ms,
                    "probed": len(probed),
                    "probe_ok": probe_ok,
                    "sub_available": sub_available,
                    "comm_available": comm_available,
                    "danmaku_ok": danmaku_ok,
                    "videoshot_ok": videoshot_ok,
                    "videoshot_transitions": videoshot_transitions,
                    "top_bvid": top["bvid"] if top else None,
                    "top_bvids": [r["bvid"] for r in results[:5]],
                    "top_candidates": [
                        {
                            "bvid": r["bvid"],
                            "title": r["title"],
                            "author": r["author"],
                            "duration_seconds": r.get("duration_seconds", 0),
                            "play_count": r.get("play_count", 0),
                            "save_rate": r.get("save_rate", 0.0),
                        }
                        for r in results[:5]
                    ],
                    "top_depth": top.get("recommended_depth") if top else None,
                    "plan_visual_need": plan_need,
                }
            )

    total_probed = sum(r["probed"] for r in rows)
    total_probe_ok = sum(r["probe_ok"] for r in rows)
    total_sub = sum(r["sub_available"] for r in rows)
    total_comm = sum(r["comm_available"] for r in rows)
    visual_counts = {
        k: sum(1 for r in rows if r["plan_visual_need"] == k)
        for k in ("REQUIRED", "VERIFY", "TEXT_ONLY")
    }
    summary = {
        "queries_run": len(rows),
        "tokenizer": tokenizer_name,
        "search_ok_rate": round(sum(1 for r in rows if r["status"] in {"ok", "partial"} and r["returned"] > 0) / max(len(rows), 1), 3),
        "avg_search_chars": round(statistics.mean(r["search_chars"] for r in rows), 1) if rows else 0,
        "avg_plan_chars": round(statistics.mean(r["plan_chars"] for r in rows), 1) if rows else 0,
        "avg_search_tokens": round(statistics.mean(r["search_tokens"] for r in rows), 1) if rows else 0,
        "avg_plan_tokens": round(statistics.mean(r["plan_tokens"] for r in rows), 1) if rows else 0,
        "avg_total_tokens": round(statistics.mean(r["total_tokens"] for r in rows), 1) if rows else 0,
        "avg_search_ms": round(statistics.mean(r["search_ms"] for r in rows), 1) if rows else 0,
        "avg_plan_ms": round(statistics.mean(r["plan_ms"] for r in rows), 1) if rows else 0,
        "anon_probe_ok_rate": round(total_probe_ok / max(total_probed, 1), 3),
        "anon_subtitle_rate": round(total_sub / max(total_probe_ok, 1), 3),
        "anon_comment_rate": round(total_comm / max(total_probe_ok, 1), 3),
        "anon_danmaku_rate": round(sum(1 for r in rows if r["danmaku_ok"]) / max(len(rows), 1), 3),
        "anon_videoshot_rate": round(sum(1 for r in rows if r["videoshot_ok"]) / max(len(rows), 1), 3),
        "avg_videoshot_transitions": round(statistics.mean(r["videoshot_transitions"] for r in rows), 2) if rows else 0,
        "visual_plan_distribution": visual_counts,
        "intent_accuracy": round(sum(1 for r in rows if r["expected_intent"] == r["inferred_intent"]) / max(len(rows), 1), 3),
    }
    if judgments:
        summary["relevance"] = score_relevance_judgments(rows, judgments)
    out: dict[str, Any] = {"summary": summary, "rows": rows}
    if capture_snapshot:
        out["snapshot"] = {"version": 1, "cases": snapshot_cases}
    return out


async def run_replay_eval(
    snapshot: dict[str, Any],
    *,
    judgments: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Deterministically replay saved raw Bilibili search API snapshots offline to evaluate ranking."""
    cases = list(snapshot.get("cases") or [])
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        svc = OptogramService(Paths.resolve(Path(td)))
        active_channels: dict[str, list[dict[str, Any]]] = {}

        class _SnapshotClient:
            async def search_videos(
                self,
                query: str,
                session_id: str,
                page: int = 1,
                limit: int = 20,
                order: str | None = None,
                allow_credential_fallback: bool = False,
            ) -> list[dict[str, Any]]:
                key = f"{query}||{order or 'totalrank'}"
                return list(active_channels.get(key) or [])[:limit]

        svc._client = lambda _sid: _SnapshotClient()  # type: ignore[assignment]

        for idx, case in enumerate(cases, start=1):
            active_channels = case.get("channels") or {}
            query = str(case.get("query") or "")
            goal = str(case.get("goal") or "summary")
            expected_intent = str(case.get("expected_intent") or "")
            related = list(case.get("related_queries") or [])
            search_res = await svc.search(
                query,
                session_id=f"replay_{idx}",
                goal=goal,
                related_queries=related,
                limit=10,
                probe=0,
            )
            results = search_res.get("results") or []
            rows.append(
                {
                    "query": query,
                    "goal": goal,
                    "expected_intent": expected_intent,
                    "inferred_intent": search_res.get("intent"),
                    "status": search_res.get("status"),
                    "pool": search_res.get("candidate_count", 0),
                    "returned": search_res.get("result_count", 0),
                    "top_bvid": results[0]["bvid"] if results else None,
                    "top_bvids": [r["bvid"] for r in results[:10]],
                    "top_candidates": [
                        {
                            "bvid": r["bvid"],
                            "title": r["title"],
                            "author": r["author"],
                            "duration_seconds": r.get("duration_seconds", 0),
                            "play_count": r.get("play_count", 0),
                            "save_rate": r.get("save_rate", 0.0),
                        }
                        for r in results[:5]
                    ],
                }
            )

    summary: dict[str, Any] = {
        "mode": "replay",
        "queries_run": len(rows),
        "non_empty_rate": round(sum(1 for r in rows if r["returned"] > 0) / max(len(rows), 1), 3),
        "intent_accuracy": round(
            sum(1 for r in rows if r["expected_intent"] == r["inferred_intent"]) / max(len(rows), 1), 3
        ),
    }
    if judgments:
        summary["relevance"] = score_relevance_judgments(rows, judgments)
    return {"summary": summary, "rows": rows}


# 10 balanced queries across all 4 intents for TREC-style 3-way pooling & ablation
POOL_10_QUERIES: tuple[str, ...] = (
    # howto (3)
    "Claude Code 教程",
    "Blender 拓扑 建模 教程",
    "Docker Compose 部署 实战教程",
    # learn (2)
    "Transformer 注意力机制 原理",
    "SQLite WAL 原理 B+树",
    # fact_check (2)
    "黎曼猜想 Claude 解决",
    "室温超导 LK99 复现 结果",
    # review (3)
    "开源 代码模型 编程能力 横评 对比",
    "NAS 飞牛 群晖 威联通 对比 评测",
    "4K 显示器 编程 护眼 推荐 对比",
)


def _merge_snapshot_pool(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconstruct the multi-channel RRF candidate pool from a saved snapshot case."""
    merged: dict[str, dict[str, Any]] = {}
    for ch_key, items in (case.get("channels") or {}).items():
        text = str(ch_key).split("||", 1)[0]
        channel = str(ch_key).split("||", 1)[1] if "||" in str(ch_key) else "totalrank"
        for rank, item in enumerate(ranking.unique_ranked_items(items), start=1):
            bvid = str(item.get("bvid") or "")
            if not bvid:
                continue
            rrf_inc = 1.0 / (60.0 + rank)
            existing = merged.get(bvid)
            if existing:
                if text not in existing["matched_queries"]:
                    existing["matched_queries"].append(text)
                if channel not in existing["_channels"]:
                    existing["_channels"].append(channel)
                existing["_rrf"] += rrf_inc
                for field in ("play_count", "comment_count", "favorites_count"):
                    existing[field] = max(int(existing.get(field) or 0), int(item.get(field) or 0))
                if not existing.get("typename") and item.get("typename"):
                    existing["typename"] = item["typename"]
            else:
                merged[bvid] = {
                    **item,
                    "matched_queries": [text],
                    "_channels": [channel],
                    "_rrf": rrf_inc,
                }
    return list(merged.values())


def score_candidate_ablation(
    item: dict[str, Any],
    primary_query: str,
    goal: str,
    intent: str,
    max_rrf: float,
    *,
    prior_save_rate: float = 0.03,
    max_log_play: float = 12.5,
    drop: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Parameterized mirror of `ranking.score_candidate` for ablation experiments.

    Supported `drop` group keys:
    - `rrf`: remove multi-channel RRF base score
    - `save_rate`: remove smoothed save-rate terms
    - `intent_bonuses`: remove per-intent structural cue bonuses (`howto`/`fact_check`/`review`/`learn`)
    - `title_gates`: remove `title_missed`, `ascii_entity_missed`, `partial_term_missed`
    - `quality_penalties`: remove `clickbait`, `low_density`, `non_knowledge`
    - `penalties`: shorthand for `title_gates` + `quality_penalties`
    """
    if not drop:
        return ranking.score_candidate(
            item,
            primary_query,
            goal,
            intent,
            max_rrf,
            prior_save_rate=prior_save_rate,
            max_log_play=max_log_play,
        )

    play = int(item.get("play_count") or 0)
    fav = int(item.get("favorites_count") or 0)
    comm = int(item.get("comment_count") or 0)
    duration = int(item.get("duration_seconds") or 0)
    title = str(item.get("title") or "")
    desc = str(item.get("description") or "")
    typename = str(item.get("typename") or "")

    rrf_norm = (float(item.get("_rrf") or 0.0) / max_rrf) if max_rrf > 0 else 0.0
    primary_rel, primary_title_cov = ranking.lexical_relevance(primary_query, title, desc)
    variant_rels = [ranking.lexical_relevance(q, title, desc)[0] for q in item.get("matched_queries", [])]
    best_rel = max([primary_rel, *variant_rels], default=0.0)
    title_missed = primary_title_cov == 0.0 and primary_rel < 0.35
    query_ascii = ranking._ascii_tokens(primary_query)
    title_lower = title.lower()
    ascii_entity_missed = bool(query_ascii) and not any(tok in title_lower for tok in query_ascii)
    spaced_terms = [
        term.strip().lower()
        for term in primary_query.split()
        if len(term.strip()) >= 2 and term.strip().lower() not in ranking.GENERIC_QUERY_TERMS
    ]
    partial_term_missed = False
    if len(spaced_terms) >= 2:
        term_hits = sum(
            1
            for term in spaced_terms
            if term in title_lower
            or (len(term) >= 3 and any(g in title_lower for g in ranking._cjk_bigrams(term)))
        )
        partial_term_missed = term_hits < (len(spaced_terms) + 1) // 2

    play_norm = min(math.log1p(max(0, play)) / max(max_log_play, 1.0), 1.0)
    save_rate_smooth = ranking.smoothed_save_rate(fav, play, prior_rate=prior_save_rate)
    save_norm = save_rate_smooth / (save_rate_smooth + max(prior_save_rate, 1e-6))
    raw_save_rate = fav / max(play, 1)
    comm_rate = comm / max(play, 1)

    links, source_tier = ranking.extract_links(desc)
    chapters = ranking.has_chapters(desc)
    clickbait = ranking.detect_clickbait(title)
    non_knowledge = ranking.is_non_knowledge(typename, duration, title, desc)
    has_analysis = ranking._any_marker(ranking.ANALYSIS_MARKERS, f"{title} {desc}")
    low_density = (duration >= 600 and raw_save_rate < 0.008 and clickbait) or (
        0 < duration < 300 and comm_rate >= 0.018 and source_tier != "primary"
    )

    score = best_rel + 0.5 * play_norm
    if "rrf" not in drop:
        score += rrf_norm
    if "save_rate" not in drop:
        score += save_norm

    if "intent_bonuses" not in drop:
        if intent == "howto":
            structural_cues = int(chapters) + int(duration >= 480)
        elif intent == "fact_check":
            structural_cues = int(source_tier == "primary") + int(has_analysis)
        elif intent == "review":
            structural_cues = int(has_analysis)
        else:
            structural_cues = int(chapters) + int(has_analysis)
        score += 0.5 * structural_cues

    if "penalties" not in drop and "title_gates" not in drop:
        if title_missed or ascii_entity_missed or partial_term_missed:
            score -= 1.0
    if "penalties" not in drop and "quality_penalties" not in drop:
        if non_knowledge:
            score -= 1.0
        if clickbait:
            score -= 0.5
        if low_density:
            score -= 0.5

    return {
        "score": round(score, 4),
        "text_relevance": round(best_rel, 3),
        "title_coverage": round(primary_title_cov, 3),
        "save_rate": round(raw_save_rate, 4),
        "comment_rate": round(comm_rate, 4),
        "source_tier": source_tier,
        "extracted_links": links,
        "signals": [],
        "non_knowledge": non_knowledge,
    }


def _rank_snapshot_case(
    case: dict[str, Any],
    *,
    variant: str = "full",
    limit: int = 10,
) -> list[dict[str, Any]]:
    query = str(case.get("query") or "")
    goal = str(case.get("goal") or "summary")
    if variant == "raw_totalrank":
        raw = list(ranking.unique_ranked_items((case.get("channels") or {}).get(f"{query}||totalrank") or []))
        return raw[:limit]
    pool = _merge_snapshot_pool(case)
    if not pool:
        return []
    max_rrf, prior_save_rate, max_log_play = ranking.pool_stats(pool)
    intent = ranking.infer_intent(query, goal)
    drop_map: dict[str, frozenset[str]] = {
        "full": frozenset(),
        "no_penalties": frozenset({"penalties"}),
        "no_title_gates": frozenset({"title_gates"}),
        "no_quality_penalties": frozenset({"quality_penalties"}),
        "no_intent_bonuses": frozenset({"intent_bonuses"}),
        "no_save_rate": frozenset({"save_rate"}),
        "no_rrf": frozenset({"rrf"}),
    }
    drop = drop_map[variant]
    scored = [
        (
            item,
            score_candidate_ablation(
                item,
                query,
                goal,
                intent,
                max_rrf,
                prior_save_rate=prior_save_rate,
                max_log_play=max_log_play,
                drop=drop,
            ),
        )
        for item in pool
    ]
    return [item for item, _ in ranking.select_mmr(scored, limit=limit)]


def build_trec_pool(
    snapshot: dict[str, Any],
    *,
    existing_judgments: dict[str, dict[str, float]] | None = None,
    query_subset: tuple[str, ...] | None = POOL_10_QUERIES,
    top_k: int = 10,
    delta_only: bool = True,
) -> dict[str, Any]:
    """Build a TREC-style 3-way pooled labeling file (current Top-10 ∪ raw totalrank Top-10 ∪ no-penalty Top-10).

    When `delta_only=True` and `existing_judgments` is provided, already-graded `(query, bvid)`
    entries are excluded so collaborators only label newly pooled candidates with zero duplicate work.
    """
    existing = existing_judgments or {}
    allowed = set(query_subset) if query_subset else None
    queries_out: list[dict[str, Any]] = []
    total_pooled = 0
    total_skipped_existing = 0
    total_to_label = 0

    for case in snapshot.get("cases") or []:
        query = str(case.get("query") or "")
        if allowed is not None and query not in allowed:
            continue
        systems = {
            "current": _rank_snapshot_case(case, variant="full", limit=top_k),
            "totalrank": _rank_snapshot_case(case, variant="raw_totalrank", limit=top_k),
            "no_penalties": _rank_snapshot_case(case, variant="no_penalties", limit=top_k),
        }
        by_bvid: dict[str, dict[str, Any]] = {}
        sources_by_bvid: dict[str, list[str]] = {}
        for sys_name, items in systems.items():
            for item in items:
                bv = str(item.get("bvid") or "")
                if not bv:
                    continue
                if bv not in by_bvid:
                    by_bvid[bv] = item
                sources_by_bvid.setdefault(bv, []).append(sys_name)

        total_pooled += len(by_bvid)
        already = existing.get(query) or {}
        candidates_out: list[dict[str, Any]] = []
        for bv, item in by_bvid.items():
            if delta_only and bv in already:
                total_skipped_existing += 1
                continue
            play = int(item.get("play_count") or 0)
            fav = int(item.get("favorites_count") or 0)
            candidates_out.append(
                {
                    "bvid": bv,
                    "title": item.get("title") or "",
                    "author": item.get("author") or "",
                    "published": format_published_date(item.get("published_at")),
                    "duration_seconds": int(item.get("duration_seconds") or 0),
                    "play_count": play,
                    "save_rate": round(fav / max(play, 1), 4),
                    "sources": sources_by_bvid[bv],
                    "url": item.get("url") or f"https://www.bilibili.com/video/{bv}",
                    "grade": already.get(bv) if not delta_only else None,
                }
            )
        total_to_label += len(candidates_out)
        queries_out.append(
            {
                "query": query,
                "goal": case.get("goal") or "",
                "expected_intent": case.get("expected_intent") or "",
                "candidates": candidates_out,
            }
        )

    return {
        "_instructions": (
            "TREC 3-way pool (current Top-10 ∪ Bilibili totalrank Top-10 ∪ no-penalty Top-10). "
            "Copy to scripts/judgments/<your-name>_pool.json and replace grade: null with 0..3 "
            "(3=top pick, 2=useful/Hit@3 & Recall@10, 1=borderline, 0=irrelevant). "
            "Already-labeled items in A.json are excluded to prevent double work."
        ),
        "_stats": {
            "queries": len(queries_out),
            "total_union_candidates": total_pooled,
            "already_labeled_skipped": total_skipped_existing,
            "new_candidates_to_label": total_to_label,
        },
        "queries": queries_out,
    }


def build_unbiased_blind_pool(
    snapshot: dict[str, Any],
    *,
    query_subset: tuple[str, ...] | None = POOL_10_QUERIES,
    top_k: int = 5,
    seed: int = 2026,
) -> dict[str, Any]:
    """Build a zero-magic-weight blind labeling pool from 4 orthogonal base signals.

    Unions Top-`top_k` from:
    1. Bilibili raw `totalrank` recall channel
    2. Bilibili raw `stow` (favorites) recall channel
    3. Pure lexical relevance (CJK 2-gram + ASCII title/description match)
    4. Pure Empirical Bayes save rate (pool-median prior, no ranker weights)

    Candidates are shuffled deterministically per query and stripped of source labels
    so annotators evaluate relevance with zero pooling/ranker bias.
    """
    allowed = set(query_subset) if query_subset else None
    rng = random.Random(seed)
    queries_out: list[dict[str, Any]] = []
    total_candidates = 0
    channel_counts = {"raw_totalrank": 0, "raw_stow": 0, "pure_lexical": 0, "pure_eb_save": 0}

    for case in snapshot.get("cases") or []:
        query = str(case.get("query") or "")
        if allowed is not None and query not in allowed:
            continue
        channels = case.get("channels") or {}
        raw_total = list(ranking.unique_ranked_items(channels.get(f"{query}||totalrank") or []))[:top_k]
        raw_stow = list(ranking.unique_ranked_items(channels.get(f"{query}||stow") or []))[:top_k]
        merged_pool = _merge_snapshot_pool(case)
        _, prior_save, _ = ranking.pool_stats(merged_pool)

        pure_lex = sorted(
            merged_pool,
            key=lambda it: ranking.lexical_relevance(
                query, str(it.get("title") or ""), str(it.get("description") or "")
            ),
            reverse=True,
        )[:top_k]
        pure_eb = sorted(
            merged_pool,
            key=lambda it: ranking.smoothed_save_rate(
                int(it.get("favorites_count") or 0),
                int(it.get("play_count") or 0),
                prior_rate=prior_save,
            ),
            reverse=True,
        )[:top_k]

        by_bvid: dict[str, dict[str, Any]] = {}
        for name, items in (
            ("raw_totalrank", raw_total),
            ("raw_stow", raw_stow),
            ("pure_lexical", pure_lex),
            ("pure_eb_save", pure_eb),
        ):
            for item in items:
                bv = str(item.get("bvid") or "")
                if not bv:
                    continue
                channel_counts[name] += 1
                if bv not in by_bvid:
                    by_bvid[bv] = item

        candidates_out: list[dict[str, Any]] = []
        for bv, item in by_bvid.items():
            play = int(item.get("play_count") or 0)
            fav = int(item.get("favorites_count") or 0)
            candidates_out.append(
                {
                    "bvid": bv,
                    "title": item.get("title") or "",
                    "author": item.get("author") or "",
                    "published": format_published_date(item.get("published_at")),
                    "duration_seconds": int(item.get("duration_seconds") or 0),
                    "play_count": play,
                    "save_rate": round(fav / max(play, 1), 4),
                    "url": item.get("url") or f"https://www.bilibili.com/video/{bv}",
                    "grade": None,
                }
            )
        rng.shuffle(candidates_out)
        total_candidates += len(candidates_out)
        queries_out.append(
            {
                "query": query,
                "goal": case.get("goal") or "",
                "expected_intent": case.get("expected_intent") or "",
                "candidates": candidates_out,
            }
        )

    return {
        "_instructions": (
            "Unbiased blind labeling pool from 4 orthogonal zero-weight base signals "
            "(raw totalrank ∪ raw stow ∪ pure lexical ∪ pure EB save_rate). "
            "Order is shuffled and source provenance is hidden. Copy to "
            "scripts/judgments/<your-name>_blind.json and set grade to 0..3 "
            "(3=top pick, 2=useful, 1=borderline, 0=irrelevant)."
        ),
        "_stats": {
            "queries": len(queries_out),
            "top_k_per_signal": top_k,
            "total_unique_candidates": total_candidates,
            "avg_candidates_per_query": round(total_candidates / max(len(queries_out), 1), 1),
            "seed": seed,
            "signal_contributions": channel_counts,
        },
        "queries": queries_out,
    }


def run_ablation_eval(
    snapshot: dict[str, Any],
    *,
    judgments: dict[str, dict[str, float]],
    query_subset: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Run ranking parameter ablation across saved search snapshots using Recall@10, Hit@3, and nDCG@5."""
    variants = (
        "full",
        "no_penalties",
        "no_title_gates",
        "no_quality_penalties",
        "no_intent_bonuses",
        "no_save_rate",
        "no_rrf",
        "raw_totalrank",
    )
    allowed = set(query_subset) if query_subset else None
    cases = [
        case
        for case in (snapshot.get("cases") or [])
        if allowed is None or str(case.get("query") or "") in allowed
    ]
    results: dict[str, dict[str, Any]] = {}
    for variant in variants:
        rows = []
        for case in cases:
            top10 = _rank_snapshot_case(case, variant=variant, limit=10)
            rows.append({"query": case["query"], "top_bvids": [it["bvid"] for it in top10]})
        results[variant] = score_relevance_judgments(rows, judgments)
    return {
        "summary": {
            "mode": "ablation",
            "queries_evaluated": len(cases),
            "variants": results,
        }
    }


async def run_offline_eval() -> dict[str, Any]:
    """Deterministic closed-loop evaluation across core video IR & retrieval gates (zero network)."""
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        svc = OptogramService(Paths.resolve(Path(td)))
        sid = "eval_offline"

        # 15-min multi-topic tech deep-dive (3 distinct topics @ 0s, 300s, 600s)
        segs_tech = []
        for i in range(30):
            segs_tech.append({"from": float(i * 10), "to": float(i * 10 + 9), "content": "Blender 法线贴图烘焙 射线距离 笼体设置 解决黑边穿模"})
        for i in range(30, 60):
            segs_tech.append({"from": float(i * 10), "to": float(i * 10 + 9), "content": "SQLite FTS5 BM25 倒排索引 WAL 日志 并发查询优化"})
        for i in range(60, 90):
            segs_tech.append({"from": float(i * 10), "to": float(i * 10 + 9), "content": "PyTorch CUDA 量化 faster-whisper Silero VAD 语音识别抗幻觉"})
        segs_tech[-1]["content"] = "最终总结：先建全片索引再按需补看画面，绝不只看开头就概括"
        vid1 = "BV1EVALTECH01_p1"
        svc.store.save_video(
            sid,
            {
                "id": vid1,
                "bvid": "BV1EVALTECH01",
                "title": "长视频技术深度串讲",
                "url": "https://www.bilibili.com/video/BV1EVALTECH01?p=1",
                "duration": 900,
                "description": "",
                "typename": "计算机技术",
                "stat": {"view": 90000, "like": 3200, "coin": 1100, "favorite": 4500, "reply": 620},
            },
            "available",
        )
        svc.store.replace_segments(sid, vid1, segs_tech)
        svc.store.replace_comments(
            sid,
            vid1,
            [
                {
                    "id": "c_errata",
                    "parent_id": None,
                    "like_count": 120,
                    "is_pinned": True,
                    "is_up": True,
                    "created_at": 1,
                    "text": "勘误：05:20 处口误，WAL checkpoint 阈值应为 1000 页不是 100 页",
                    "reply_count": 12,
                }
            ],
        )
        ev_id = svc.store.add_evidence(
            sid,
            vid1,
            "visual_ocr",
            "Bake Settings: Max Ray Distance = 0.05m | Extrusion = 0.02m",
            start_seconds=310.0,
            end_seconds=340.0,
        )

        # 1. TextTiling topic chapter boundary accuracy
        chapters = svc.store.topic_chapters(sid, vid1, duration=900.0)
        boundaries = [ch["end"] for ch in chapters[:-1]]
        hit_300 = any(abs(b - 300) <= 30 for b in boundaries)
        hit_600 = any(abs(b - 600) <= 30 for b in boundaries)
        checks.append({"metric": "chapter_boundary_300s", "passed": hit_300, "detail": boundaries})
        checks.append({"metric": "chapter_boundary_600s", "passed": hit_600, "detail": boundaries})

        # 2. FTS5 BM25 + structured time-intent recall (5 queries)
        q_cases = [
            ("fts_cjk_topic", "笼体黑边怎么解决", "法线贴图烘焙"),
            ("fts_ascii_topic", "FTS5 BM25 WAL", "倒排索引"),
            ("time_explicit_mmss", "05:20 讲了什么", "SQLite"),
            ("time_relative_last", "最后2分钟说了啥", "最终总结"),
            ("time_positional_end", "片尾结论", "绝不只看开头就概括"),
        ]
        for name, query, expected in q_cases:
            ans = svc.ask(vid1, query, session_id=sid)
            ok = expected in (ans.get("transcript_matches") or "")
            checks.append({"metric": name, "passed": ok})

        # 3. Persisted evidence_id retrieval via FTS5
        ans_ev = svc.ask(vid1, "Max Ray Distance 参数是多少", session_id=sid)
        ev_ok = any(e["evidence_id"] == ev_id for e in (ans_ev.get("evidence_matches") or []))
        checks.append({"metric": "evidence_id_recall", "passed": ev_ok})

        # 4. Coverage honesty (truncated read + query mode + comment sample gap)
        tr_trunc = await svc.read(vid1, kind="transcript", max_chars=800, session_id=sid)
        checks.append(
            {
                "metric": "honest_truncated_coverage",
                "passed": bool(tr_trunc["truncated"]) and tr_trunc["coverage"]["coverage_pct"] < 50.0,
            }
        )
        tr_query = await svc.read(vid1, kind="transcript", query="最终总结", session_id=sid)
        checks.append(
            {
                "metric": "honest_query_coverage_mode",
                "passed": tr_query["coverage"]["mode"] == "query" and tr_query["coverage"]["coverage_pct"] < 25.0,
            }
        )
        comm = await svc.read(vid1, kind="comments", session_id=sid)
        checks.append(
            {
                "metric": "honest_comment_gap_warning",
                "passed": comm.get("total_comments") == 620 and "sample_warning" in comm,
            }
        )

        # 5. Unified Timeline Video IR alignment (speech + OCR evidence + comment errata at 05:20)
        tl = await svc.read(vid1, kind="timeline", start=300, end=360, session_id=sid)
        tl_ok = (
            "SQLite" in (tl.get("speech") or "")
            and any(e["evidence_id"] == ev_id for e in (tl.get("evidences") or []))
            and any("1000 页" in a["text"] for a in (tl.get("comment_anchors") or []))
        )
        checks.append({"metric": "timeline_ir_alignment", "passed": tl_ok})

        # 6. Token compression ratio (compact vs detail)
        tr_c = await svc.read(vid1, kind="transcript", max_chars=14000, session_id=sid)
        tr_d = await svc.read(vid1, kind="transcript", max_chars=14000, detail=True, session_id=sid)
        tok_c, tok_name = count_tokens_real(json.dumps(tr_c, ensure_ascii=False))
        tok_d, _ = count_tokens_real(json.dumps(tr_d, ensure_ascii=False))
        ratio = round(tok_c / max(tok_d, 1), 3)
        checks.append({"metric": "compact_token_ratio", "passed": ratio < 0.55, "detail": ratio})

    passed_count = sum(1 for c in checks if c["passed"])
    summary = {
        "mode": "offline",
        "tokenizer": tok_name,
        "checks_total": len(checks),
        "checks_passed": passed_count,
        "pass_rate": round(passed_count / max(len(checks), 1), 3),
        "compact_token_ratio": ratio,
    }
    return {"summary": summary, "checks": checks}


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Run optogram closed-loop evaluation benchmark")
    parser.add_argument(
        "--mode",
        choices=("offline", "live", "replay", "ablation", "all"),
        default="live",
        help="Evaluation mode: offline (deterministic CI), live (Bilibili), replay (offline ranking snapshot), ablation (parameter ablation over snapshot), or all",
    )
    parser.add_argument("--limit", type=int, default=20, help="Number of live benchmark queries to run (1-20)")
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Delay in seconds between live queries to avoid anonymous WBI soft rate limits (default: 1.5)",
    )
    parser.add_argument("--json-out", type=Path, help="Optional path to save full JSON report")
    parser.add_argument(
        "--snapshot-out",
        type=Path,
        help="In live mode, save raw search API responses to this JSON fixture for deterministic offline replay",
    )
    parser.add_argument(
        "--label-template",
        type=Path,
        help="Write a human-friendly relevance labeling JSON file (top 5 candidates per query with grade=null)",
    )
    parser.add_argument(
        "--build-pool",
        type=Path,
        help="Write a TREC 3-way pooled delta labeling JSON (current ∪ totalrank ∪ no_penalties Top-10, skipping already-labeled items)",
    )
    parser.add_argument(
        "--build-blind-pool",
        type=Path,
        help="Write a zero-weight unbiased blind pool JSON (raw totalrank ∪ raw stow ∪ pure lexical ∪ pure EB save_rate, shuffled & source-hidden)",
    )
    parser.add_argument(
        "--pool-all-queries",
        action="store_true",
        help="Include all 20 snapshot queries in --build-pool / --mode ablation instead of the 10-query balanced subset",
    )
    parser.add_argument(
        "--snapshot",
        type=Path,
        default=Path("tests/fixtures/search_snapshot.json"),
        help="Saved search snapshot JSON for --mode replay",
    )
    parser.add_argument(
        "--judgments",
        type=Path,
        help="Path to a judgments directory (merges *.json, skipping _*.json) or a single JSON file",
    )
    parser.add_argument(
        "--min-ndcg",
        type=float,
        default=0.0,
        help="Optional regression guard: fail with exit code 2 if nDCG@5 falls below this threshold",
    )
    parser.add_argument(
        "--min-hit3",
        type=float,
        default=0.0,
        help="Optional regression guard: fail with exit code 2 if Hit@3 falls below this threshold",
    )
    parser.add_argument(
        "--max-avg-tokens",
        type=float,
        default=0,
        help="Optional regression guard: fail with exit code 2 if live avg_total_tokens exceeds this threshold",
    )
    args = parser.parse_args()

    judgments: dict[str, dict[str, float]] | None = None
    judgments_meta: dict[str, Any] | None = None
    if args.judgments and args.judgments.exists():
        judgments, judgments_meta = load_judgments_with_meta(args.judgments)

    report: dict[str, Any] = {}
    if args.mode in {"offline", "all"}:
        report["offline"] = asyncio.run(run_offline_eval())
    if args.mode in {"live", "all"}:
        live_report = asyncio.run(
            run_benchmark(
                max(1, min(args.limit, len(BENCHMARK_QUERIES))),
                judgments=judgments,
                delay_seconds=max(0.0, args.delay),
                capture_snapshot=bool(args.snapshot_out),
            )
        )
        if args.snapshot_out and "snapshot" in live_report:
            args.snapshot_out.parent.mkdir(parents=True, exist_ok=True)
            args.snapshot_out.write_text(
                json.dumps(live_report.pop("snapshot"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        report["live"] = live_report
        if args.label_template:
            args.label_template.parent.mkdir(parents=True, exist_ok=True)
            args.label_template.write_text(
                json.dumps(build_label_template(live_report["rows"]), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    if args.mode == "replay":
        snapshot_data = json.loads(args.snapshot.read_text(encoding="utf-8"))
        replay_report = asyncio.run(run_replay_eval(snapshot_data, judgments=judgments))
        if judgments_meta and "relevance" in replay_report["summary"]:
            replay_report["summary"]["relevance"].update(judgments_meta)
        report["replay"] = replay_report
        if args.label_template:
            args.label_template.parent.mkdir(parents=True, exist_ok=True)
            args.label_template.write_text(
                json.dumps(build_label_template(replay_report["rows"]), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    if args.mode == "ablation":
        snapshot_data = json.loads(args.snapshot.read_text(encoding="utf-8"))
        subset = None if args.pool_all_queries else POOL_10_QUERIES
        ablation_report = run_ablation_eval(
            snapshot_data,
            judgments=judgments or {},
            query_subset=subset,
        )
        report["ablation"] = ablation_report
    if args.build_pool:
        snapshot_data = json.loads(args.snapshot.read_text(encoding="utf-8"))
        subset = None if args.pool_all_queries else POOL_10_QUERIES
        pool_doc = build_trec_pool(
            snapshot_data,
            existing_judgments=judgments or {},
            query_subset=subset,
            delta_only=True,
        )
        args.build_pool.parent.mkdir(parents=True, exist_ok=True)
        args.build_pool.write_text(
            json.dumps(pool_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if not report:
            report["pool"] = {"summary": pool_doc["_stats"]}
    if args.build_blind_pool:
        snapshot_data = json.loads(args.snapshot.read_text(encoding="utf-8"))
        subset = None if args.pool_all_queries else POOL_10_QUERIES
        blind_doc = build_unbiased_blind_pool(snapshot_data, query_subset=subset)
        args.build_blind_pool.parent.mkdir(parents=True, exist_ok=True)
        args.build_blind_pool.write_text(
            json.dumps(blind_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if not report:
            report["blind_pool"] = {"summary": blind_doc["_stats"]}

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    output = (
        report[args.mode]["summary"]
        if args.mode in report
        else {k: v["summary"] for k, v in report.items()}
    )
    print(json.dumps(output, ensure_ascii=False, indent=2))

    if "offline" in report and report["offline"]["summary"]["pass_rate"] < 1.0:
        raise SystemExit(2)
    if args.max_avg_tokens and "live" in report and report["live"]["summary"]["avg_total_tokens"] > args.max_avg_tokens:
        raise SystemExit(2)
    rel_block = (
        (report.get("replay") or report.get("live") or {}).get("summary", {}).get("relevance") or {}
    )
    if args.min_ndcg and (rel_block.get("ndcg_at_5") or 0.0) < args.min_ndcg:
        raise SystemExit(2)
    if args.min_hit3 and (rel_block.get("hit_at_3") or 0.0) < args.min_hit3:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
