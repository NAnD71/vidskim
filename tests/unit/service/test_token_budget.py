"""Token-budget regression tests measured with a real tokenizer (tiktoken o200k_base)."""

from __future__ import annotations

import json

import pytest
from fakes import FakeClient

from optogram.paths import Paths
from optogram.service import OptogramService
from optogram.service.usage import count_tokens_real, estimate_tokens


class RealisticSearchClient(FakeClient):
    async def search_videos(self, query, session_id, page=1, limit=20, order=None):
        items = []
        for idx in range(1, 11):
            items.append(
                {
                    "bvid": f"BV15PVb6gE{idx:02d}"[:12],
                    "aid": 1000 + idx,
                    "title": f"【Blender实战】法线贴图烘焙黑边接缝锯齿彻底解决教程 第{idx}讲",
                    "author": f"技术UP主_{idx}",
                    "author_mid": str(100 + idx),
                    "typename": "野生技术协会",
                    "duration_seconds": 600 + idx * 60,
                    "play_count": 50000 * idx,
                    "comment_count": 320,
                    "favorites_count": 4800 * idx,
                    "published_at": 1730000000,
                    "description": (
                        "本视频详细讲解 Blender 4.2/5.0 法线贴图烘焙出现黑边、接缝、锯齿、穿模的底层原因，"
                        "完整演示射线距离、笼体设置、色彩空间 Non-Color、16bit PNG 输出以及常见避坑清单。"
                        "源码与工程文件见评论区置顶链接。"
                    ),
                    "url": f"https://www.bilibili.com/video/BV15PVb6gE{idx:02d}"[:43],
                }
            )
        return items


@pytest.mark.asyncio
async def test_concise_search_and_plan_stay_within_real_token_budget(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda session_id: RealisticSearchClient())

    concise = await service.search(
        "Blender 法线贴图烘焙黑边",
        session_id="ses_budget",
        goal="排坑对比",
        limit=10,
        probe=2,
    )
    detailed = await service.search(
        "Blender 法线贴图烘焙黑边",
        session_id="ses_budget",
        goal="排坑对比",
        limit=10,
        probe=2,
        detail=True,
    )

    concise_json = json.dumps(concise, ensure_ascii=False)
    detailed_json = json.dumps(detailed, ensure_ascii=False)
    concise_tokens, tokenizer = count_tokens_real(concise_json)
    detailed_tokens, _ = count_tokens_real(detailed_json)

    assert tokenizer.startswith("tiktoken:")
    # Regression guard: 10-result concise search with 2 probes must stay lean and far smaller than detail=True
    assert concise_tokens < 1750, f"concise search bloated to {concise_tokens} tokens ({len(concise_json)} chars)"
    assert len(concise_json) < 3600
    assert concise_tokens < detailed_tokens * 0.55

    plan = await service.plan("BV15PVb6gE01", goal="核对界面参数", session_id="ses_budget")
    plan_json = json.dumps(plan, ensure_ascii=False)
    plan_tokens, _ = count_tokens_real(plan_json)
    assert plan_tokens < 350, f"concise plan bloated to {plan_tokens} tokens ({len(plan_json)} chars)"
    assert "token_usage" not in plan
    assert "evidence_tokens_est" in plan
    assert "next_step" in plan  # dynamic next_step is preserved

    # Calibrated offline heuristic should track real tiktoken within a reasonable band
    est = estimate_tokens(concise_json)
    assert 0.65 * concise_tokens <= est <= 1.35 * concise_tokens

    # Concise transcript & comment reads must be far smaller than detail=True raw JSON arrays
    long_segs = [
        {"from": float(i * 2.5), "to": float(i * 2.5 + 2.4), "content": f"这是一段第{i}句字幕讲解核心原理和参数配置"}
        for i in range(180)
    ]
    service.store.replace_segments("ses_budget", "BV15PVb6gE01_p1", long_segs)
    tr_concise = await service.read("BV15PVb6gE01", kind="transcript", session_id="ses_budget", max_chars=14000)
    tr_detail = await service.read("BV15PVb6gE01", kind="transcript", session_id="ses_budget", max_chars=14000, detail=True)
    tr_concise_tok, _ = count_tokens_real(json.dumps(tr_concise, ensure_ascii=False))
    tr_detail_tok, _ = count_tokens_real(json.dumps(tr_detail, ensure_ascii=False))
    assert tr_concise_tok < tr_detail_tok * 0.55, f"concise transcript {tr_concise_tok} not lean enough vs detail {tr_detail_tok}"
