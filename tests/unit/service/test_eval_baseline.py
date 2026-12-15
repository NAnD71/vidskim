"""CI regression guard for the closed-loop offline evaluation baseline."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load_benchmark_module():
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "benchmark.py"
    spec = importlib.util.spec_from_file_location("optogram_benchmark", script_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_offline_closed_loop_eval_baseline_passes_all_gates():
    bench = _load_benchmark_module()
    report = await bench.run_offline_eval()
    failed = [c for c in report["checks"] if not c["passed"]]
    assert not failed, f"Offline eval baseline failed gates: {failed}"
    assert report["summary"]["pass_rate"] == 1.0
    assert report["summary"]["compact_token_ratio"] < 0.55


def test_relevance_judgments_ndcg_at_5_and_hit_at_3():
    bench = _load_benchmark_module()
    assert bench.compute_ndcg_at_k(["BV_BEST", "BV_OK", "BV_BAD"], {"BV_BEST": 3, "BV_OK": 2, "BV_BAD": 0}) == 1.0
    assert bench.compute_ndcg_at_k(["BV_BAD", "BV_OK", "BV_BEST"], {"BV_BEST": 3, "BV_OK": 2}) < 0.7

    rows = [
        {"query": "q1", "top_bvids": ["BV1", "BV2", "BV3"]},
        {"query": "q2", "top_bvids": ["BV9", "BV8", "BV7"]},
    ]
    judgments = {
        "q1": {"BV1": 3, "BV2": 1},
        "q2": {"BV9": 0, "BV8": 1, "BV7": 0, "BV_MISSED": 3},
    }
    rel = bench.score_relevance_judgments(rows, judgments)
    assert rel["labeled_queries"] == 2
    assert rel["hit_at_3"] == 0.5
    assert 0.5 < rel["ndcg_at_5"] < 0.7


@pytest.mark.asyncio
async def test_offline_ranking_replay_with_snapshot_and_template_judgments():
    bench = _load_benchmark_module()
    snapshot = {
        "version": 1,
        "cases": [
            {
                "expected_intent": "howto",
                "query": "Blender 拓扑 建模 教程",
                "goal": "角色布线和重拓扑实操",
                "related_queries": ["Blender 角色布线 重拓扑"],
                "channels": {
                    "Blender 拓扑 建模 教程||totalrank": [
                        {
                            "bvid": "BV1GOOD11111",
                            "aid": 1,
                            "title": "Blender 角色重拓扑与布线实战教程（完整工作流）",
                            "author": "3D老师",
                            "author_mid": 10,
                            "typename": "计算机技术",
                            "duration_seconds": 900,
                            "play_count": 80000,
                            "comment_count": 300,
                            "favorites_count": 9000,
                            "published_at": 1730000000,
                            "description": "角色布线重拓扑实操",
                            "tags": "Blender,拓扑,教程",
                            "url": "https://www.bilibili.com/video/BV1GOOD11111",
                        },
                        {
                            "bvid": "BV1NOISE2222",
                            "aid": 2,
                            "title": "震惊！3秒钟搞定建模",
                            "author": "营销号",
                            "author_mid": 20,
                            "typename": "日常",
                            "duration_seconds": 25,
                            "play_count": 200000,
                            "comment_count": 50,
                            "favorites_count": 200,
                            "published_at": 1730000000,
                            "description": "",
                            "tags": "",
                            "url": "https://www.bilibili.com/video/BV1NOISE2222",
                        },
                    ]
                },
            }
        ],
    }
    raw_template = {
        "queries": [
            {
                "query": "Blender 拓扑 建模 教程",
                "candidates": [
                    {"bvid": "BV1GOOD11111", "grade": 3},
                    {"bvid": "BV1NOISE2222", "grade": 0},
                    {"bvid": "BV1UNLABELED", "grade": None},
                ],
            }
        ]
    }
    judgments = bench.load_judgments(raw_template)
    report = await bench.run_replay_eval(snapshot, judgments=judgments)
    assert report["summary"]["queries_run"] == 1
    assert report["summary"]["intent_accuracy"] == 1.0
    assert report["summary"]["relevance"]["ndcg_at_5"] == 1.0
    assert report["summary"]["relevance"]["hit_at_3"] == 1.0


def test_multi_annotator_directory_aggregation(tmp_path: Path):
    import json

    bench = _load_benchmark_module()
    jdir = tmp_path / "judgments"
    jdir.mkdir()
    # _template.json must be ignored automatically
    (jdir / "_template.json").write_text(
        json.dumps({"queries": [{"query": "q1", "candidates": [{"bvid": "BV1", "grade": 0}]}]}),
        encoding="utf-8",
    )
    (jdir / "alice.json").write_text(
        json.dumps(
            {
                "queries": [
                    {
                        "query": "q1",
                        "candidates": [
                            {"bvid": "BV1", "grade": 3},
                            {"bvid": "BV2", "grade": 1},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (jdir / "bob.json").write_text(
        json.dumps(
            {
                "queries": [
                    {
                        "query": "q1",
                        "candidates": [
                            {"bvid": "BV1", "grade": 2},
                            {"bvid": "BV2", "grade": None},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    aggregated, meta = bench.load_judgments_with_meta(jdir)
    assert aggregated == {"q1": {"BV1": 2.5, "BV2": 1.0}}
    assert meta["annotators"] == ["alice", "bob"]
    assert meta["overlap_items"] == 1
    assert meta["mean_abs_diff"] == 1.0


def test_bpref_counts_only_judged_candidates():
    bench = _load_benchmark_module()
    # bpref ignores unjudged candidates completely
    grades = {"BV_REL": 3.0, "BV_NONREL": 0.0}
    assert bench.compute_bpref(["BV_UNJUDGED_1", "BV_REL", "BV_NONREL"], grades) == 1.0
    assert bench.compute_bpref(["BV_NONREL", "BV_REL"], grades) == 0.0


def test_plan_ground_truth_novel_ocr_and_fn_rate():
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "eval_plan_ground_truth.py"
    spec = importlib.util.spec_from_file_location("eval_plan_ground_truth", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Identical OCR and transcript -> no novel visual info
    same = mod.extract_novel_ocr_tokens(
        "SQLite WAL 模式使用 B+ 树索引",
        "今天讲 SQLite WAL 模式使用 B+ 树索引的原理",
    )
    assert same["has_visual_info"] is False

    # Substantive code/parameter table on screen not spoken in transcript -> visual info
    novel = mod.extract_novel_ocr_tokens(
        "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; cache_size=-64000; busy_timeout=5000; mmap_size=268435456;",
        "我们把数据库参数调优一下，性能就能提升很多。",
    )
    assert novel["has_visual_info"] is True
    assert novel["novel_token_count"] >= 8

    # Plan flags window [60, 120] but misses visually informative window [180, 240]
    plan = {
        "overall_visual_need": "REQUIRED",
        "candidates": [{"start": 70, "end": 110, "visual_need": "REQUIRED"}],
    }
    gt_windows = [
        {"start": 0, "end": 60, "has_visual_info": False, "novel_token_count": 2, "novel_ratio": 0.1},
        {"start": 60, "end": 120, "has_visual_info": True, "novel_token_count": 14, "novel_ratio": 0.6},
        {"start": 180, "end": 240, "has_visual_info": True, "novel_token_count": 12, "novel_ratio": 0.5},
    ]
    res = mod.evaluate_plan_against_ground_truth(plan, gt_windows)
    assert res["tp"] == 1
    assert res["fn"] == 1
    assert res["fp"] == 0
    assert res["tn"] == 1
    assert res["text_only_fn_rate"] == 0.5
    assert res["recall"] == 0.5
